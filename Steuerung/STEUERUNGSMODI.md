# Steuerungsmodi der WP-Steuerung

Diese Datei beschreibt **alle Steuerungsmodi** der Wärmepumpen-Steuerung sowie die
**Prioritäten-Engine** (Regel-Engine), die seit der Umstellung die eigentliche
Schaltlogik übernimmt. Sie ergänzt [`REGELWERK.md`](REGELWERK.md), das die
Gesamtlogik aus Regelsicht beschreibt.

---

## 1. Einordnung & Begriffsklärung

Die Steuerung wurde von einer **modusbasierten Logik** auf eine
**prioritätenbasierte Regel-Engine** umgestellt
(`archive/legacy_control_logic.py` ist Archiv, `priority_control.py` +
`priority_control_logic.py` sind live). Dadurch existieren **drei
Bedeutungsebenen** des Wortes „Modus":

| Ebene | Was ist das? | Wo sichtbar? |
|---|---|---|
| **Bedienmodi** | Vom Nutzer (Webapp/API/Telegram) oder automatisch geschaltete Sonderzustände, die Parameter der Regeln **verschieben** | Webapp-Schalter, Telegram-Buttons |
| **Regel-Modi** | Die aktuell **gewinnende Regel** der Prioritäten-Engine (= „Aktueller Modus"-Anzeige) | Webapp `mode.current`, Telegram-Status, CSV-Log |
| **Sperr-/Schutzzustände** | Dauerhafte oder temporäre Blockaden unabhängig von den Regeln | `blocking_reason` in Webapp/API |

> **Wichtig:** `state.control.previous_modus` enthält heute den **Namen der
> Gewinner-Regel** (z. B. `Abweichung`, `PV_unten`, `CalcStart`), nicht mehr den
> alten Betriebsmodusnamen. Der Initialwert beim Start ist `"Normalmodus"`.

### 1.1 Aufrufweg der Engine (Überblick)

```
main.run_logic_step()
  └─ pcl.determine_mode_and_setpoints(state, t_unten, t_mittig, learning_engine)
      ├─ _baue_effektive_config(state)                  (Bad-/Urlaubs-/Sommer-Offsets, tiefe Kopie)
      ├─ _hole_gelernte_werte(...)                      (Lernen: update + get_learned_*, s. Kap. 3.4)
      ├─ _berechne_pv_fenster(...)                      (PV-Fenster + Quellen-Gate)
      ├─ pcl.bewerte_alle_regeln(...)                  (alle 12+ Regeln)
      └─ Gewinner → Setpoints extrahieren (_extract_*)
      └─ Rückgabe { modus, soll_einschalten, gewinner_ergebnis, ... }
  ├─ handle_compressor_off(...) / handle_compressor_on(...)   (Mindestlauf-/pausen, Boiler-Max)
  └─ Legionellen-Lifecycle-Tracking
```

> **Refactoring 11/2026:** `determine_mode_and_setpoints` war ein ~850-Zeilen-Monolith
> und ist jetzt auf **~345 Zeilen** geschrumpft. Die klar abgrenzbaren Blöcke sind
> ausgelagert und einzeln testbar:
>
> | Funktion | Zweck |
> |---|---|
> | `_baue_effektive_config(state)` | Config-Kopie mit Bademodus- (+), Urlaubs- (−), Sommer-Offset (−) |
> | `_hole_gelernte_werte(...)` | `learning_engine.update(...)` + alle `get_learned_*`-Abfragen |
> | `_berechne_pv_fenster(...)` | PV-Fenster-Berechnung + Quellen-Gate (fail-open ohne Prognose) |
> | `_pruefe_calcstart_nachtsperre(...)` | CalcStart-Zielzeit vs. Nachtsperre (Warnung) |
> | `_logge_bewertung(...)` | kompakte Regel-Bewertung loggen |
> | `_schreibe_setpoints(...)` | Gewinner + Ein-/Ausschaltpunkte in State |
> | `_ziehe_notfall_nach(...)` | Notfall-Lauf (Prio 110) nachziehen |
> | `_baue_ergebnis_objekt(...)` | Rückgabe-Dict bauen |
> | `_debounce_und_bestaetige(...)` | Debounce + Mindesthaltezeit + Bestätigung |
> | `_schreibe_entscheidungslog(...)` | Entscheidungslog (JSONL) schreiben |
>
> Die Schalt-Entscheidung (`handle_compressor_on/off`) ist ebenfalls in
> Schutz-Helfer zerlegt: `_pruefe_boiler_max_off`, `_pruefe_boiler_max_naehe`,
> `_pruefe_start_antizipation`. In der Hauptfunktion verbleiben nur die stark
> verwobenen Teile (Regel-Engine-Aufruf, Schichtungs-/PV-Logik).

---

## 2. Bedienmodi (benutzer-schaltbar / automatisch)

### 2.1 Normalmodus

- **Flag:** `state.control.previous_modus = "Normalmodus"` (Initialwert)
- **Wirkung:** Kein Offset; alle Regeln arbeiten mit den unveränderten Sollwerten
  aus `wp_steuerung_parameter.json`.
- **Aktivierung:** Wird automatisch übernommen, wenn kein Sondermodus gesetzt ist
  und gerade keine andere Gewinner-Regel den Modus setzt.

### 2.2 🛁 Bademodus (erhöhter Warmwasserbedarf)

- **Flag:** `state.bademodus_aktiv` (Boolean)
- **Ausschließlichkeit:** Das Aktivieren des Bademodus deaktiviert den
  Urlaubsmodus; umgekehrt deaktiviert das Aktivieren des Urlaubsmodus den
  Bademodus. Deaktivieren eines Modus bleibt unabhängig.
- **Schaltung:** Webapp-Schalter → `POST /control {command: "set_mode", mode:
  "bademodus"}`; Telegram-Button „🛁 Bademodus"; nur die Werte
  `bademodus`/`urlaubsmodus` sind als Modénamen erlaubt
  (`api.py: ALLOWED_MODES`).
- **Wirkung** (`_baue_effektive_config`):
  - `calculated_start.solltemperatur_c` und alle
    `calculated_start.etappen[].solltemperatur_c` werden um
    `bademodus.solltemperatur_erhoehung_c` erhöht (Standard **+3.0 K**).
  - `abweichung.solltemperatur_c` bleibt unverändert; die Abweichungs-Regel
    wird durch den Bademodus **nicht** aktiviert.
  - `calculated_start.tmax_c` bleibt als Sicherheitslimit unverändert. Ziel
    und Limit behalten mindestens 1 K Abstand.
  - Die Nachtsperre von CalcStart gilt weiterhin; es gibt keinen Bypass über
    die Abweichungs-Regel.
- **Deaktivierung:** Schalter/Telegram „🛁 Bademodus aus" → Flag auf `False`.

### 2.3 🌴 Urlaubsmodus (Sparmodus/Abwesenheit)

- **Flag:** `state.urlaubsmodus_aktiv` (Boolean) + `urlaubsmodus_start/ende`
  (datetimes, nur Telegram-Variante)
- **Ausschließlichkeit:** Der Urlaubsmodus und der Bademodus können nicht
  gleichzeitig aktiv sein. Bei alten inkonsistenten Persistenz-Ständen hat der
  Urlaubsmodus Vorrang.
- **Schaltung:** Telegram „🌴 Urlaub" mit **Zeitauswahl (Dauer)**;
  Webapp-Schalter `set_mode/mode=urlaubsmodus`.
- **Wirkung:** Die eigene Regel `Urlaubsmodus` (unmittelbar unter dem
  Notfallschutz, Standard **Prio 109**) blockiert neue Heizstarts. Ein bereits
  laufender Zyklus darf normal beendet werden.
  `abweichung.solltemperatur_c` wird nicht mehr verändert;
  `[Urlaubsmodus].URLAUBSABSENKUNG` ist damit ein Legacy-Wert.
- **Sicherheitsvorrang:** Der Notfallschutz (Prio **110**) bleibt über dem
  Urlaubsmodus und kann auch während der Abwesenheit heizen.
- **Besonderheit:** Telegram-Aktivierung fragt die Dauer ab (1–7 Tage) und
  setzt automatisch `urlaubsmodus_ende = now + duration`; die
  Telegram-UI deaktiviert nach Ablauf automatisch.

### 2.4 ☀️ Sommer-Modus (automatisch, PV-Prognose-basiert)

- **Flag:** `state.sommer_modus_aktiv` (Boolean) + Zähler `sommer_modus_zaehler`
- **Bewertung:** `logic_utils.evaluate_sommer_modus` (1× pro Kalendertag, nach
  Forecast-Update):
  - Prognose „gut" = **heute, morgen UND übermorgen** jeweils ≥
    `sommer_modus.mindest_prognose_wh` (Standard **2000** Wh/m²).
  - Nach **`benoetigte_tage`** (Standard **3**) aufeinanderfolgenden guten Tagen
    wird der Modus aktiviert.
  - Schlechte oder unvollständige Prognose setzt die Serie zurück und
    deaktiviert den Modus **sofort** (konservativ); Datenlücke > 1 Tag bricht
    die Serie ebenfalls.
- **Wirkung** (`wende_sommer_offset_an` auf die effektive Config):
  - `calculated_start.solltemperatur_c` und alle Etappenziele − `temperatur_offset_c`
    (Standard **−3.0 K**); `abweichung.solltemperatur_c` bleibt unverändert
  - Alle PV-Regeln `ausschalten_bei_c` − `pv_ausschalt_offset_c`
    (Standard **−2.0 K** → 46 °C statt 48 °C)
  - **Synchron dazu** `einschalten_bei_c` − `pv_einschalt_offset_c`
    (Standard **−2.0 K** → 40 °C statt 42 °C) – dadurch bleibt die Hysterese
    erhalten und das Taktverhalten verbessert sich
    („Sommer-Modus Hysterese"-Anforderung).
  - Garantien (MinTemp/Notfallschutz) bleiben unangetastet.
- **Bademodus-Vorrang:** Ist der **Bademodus** aktiv, wird der Sommer-Offset
  **temporär ausgesetzt** (`if not state.bademodus_aktiv`), damit die
  Temp-Anhebung (+3 K) des Bademodus nicht neutralisiert wird.

> **Warum:** Im Sommer scheint fast täglich die Sonne → der Boiler muss nicht
> jeden Tag auf 44 °C+ hochgeheizt werden; morgen kommt ja wieder PV-Strom.

### 2.5 Übersicht Bedienmodi

| Modus | Flag (State) | Effektive Änderung | Standard | Quelle |
|---|---|---|---|---|
| Normal | `previous_modus="Normalmodus"` | – | – | – |
| Bademodus | `bademodus_aktiv` | CalcStart-Ziele **+3.0 K**, Sicherheitslimit unverändert; deaktiviert Urlaubsmodus | `bademodus.solltemperatur_erhoehung_c=3.0` | JSON |
| Urlaubsmodus | `urlaubsmodus_aktiv` | Eigene Regel unmittelbar unter Notfallschutz (Standard **Prio 109**): keine neuen Starts; laufender Zyklus endet normal; deaktiviert Bademodus | – | State |
| Sommer-Modus | `sommer_modus_aktiv` | CalcStart-Ziele **−3.0 K**, PV-Ausschaltpunkte **−2.0 K** nach 3 guten Tagen | `sommer_modus.*` | JSON |

---

## 3. Die Prioritäten-Engine (genaue Beschreibung)

### 3.1 Architektur & Dateien

| Datei | Rolle |
|---|---|
| `priority_control.py` | **Regeln** (`evaluate_*`-Funktionen), `RegelErgebnis`, `bewerte_alle_regeln`, `formatiere_ergebnisse` |
| `priority_control_logic.py` | **Orchestrierung**: `determine_mode_and_setpoints`, Gewinner-Debounce, Setpoint-Extraktion, `handle_compressor_on/off`, Taktschutz, Boiler-Maximum, Sicherheits-Checks |
| `json_config.py` | Typsichere Pydantic-Modelle für alle Regel-Konfigurationen |
| `learning_engine.py` | Selbstlernende Parameter (Heizraten, Zapf-Zeiten, Forecast-Kalibrierung, Surplus-Profil) |
| `main.py` | Hauptloop, `run_logic_step`, Sommer-/Legionellen-Tracking |

### 3.2 Das Daten-Schema `RegelErgebnis`

Jede Regel liefert pro Zyklus genau ein `RegelErgebnis`:

```python
@dataclass
class RegelErgebnis:
    name: str                       # Anzeigename, z.B. "PV_unten"
    prioritaet: int                 # höher = wichtiger
    aktiv: bool                     # Regel "im Spiel"? (sonst: sensoren fehlen, Nachtsperre, etc.)
    einschalten: Optional[bool]     # True=EIN  |  False=AUS  |  None=keine Aktion
    grund: str                      # lesbarer Entscheidungsgrund (Log/Webapp)
    regel_dict: Optional[Dict]      # optionale Zusatzdaten für Fehlersuche
```

- **`aktiv=False`** → Regel darf *nicht* gewinnen (z. B. Sensor fehlt, Nachtsperre,
  Konfig inaktiv).
- **`einschalten=None`** → Regel ist bewertungsfähig, will aber *gerade keine
  Aktion* („stumm"/Hysterese) und blockiert damit auch keine andere Regel.
- **`einschalten=True/False`** → klare Entscheidung; nur solche Regeln kommen in
  die Gewinner-Auswahl.

### 3.3 Ablauf von `bewerte_alle_regeln` (Schritt für Schritt)

Die Funktion bekommt ihre Eingaben als **`RuleContext`-Dataclass** (in
`priority_control.py`); der öffentliche `bewerte_alle_regeln`-Wrapper baut sie
aus den bisherigen Keyword-Argumenten. Sie erhält die **effektive Config**
(inkl. Bad-/Urlaub-/Sommer-Offsets), Sensorwerte, Solardaten, Lernwerte und Flags.

Ablauf:

1. **Alle Regeln in fester Reihenfolge bewerten** (Reihenfolge ist fürs Ergebnis
   egal, da später nach Priorität sortiert wird):
   -1. `Notfallschutz` (`evaluate_notfallschutz`)
   0. `Wochenende` (`evaluate_wochenende`)
   1. `Einspeisung` (`evaluate_einspeisung`)
   1a. **jede PV-Regel** aus `config.pv_regeln[]` (`evaluate_pv_regel`)
   2. `Komfort` (`evaluate_komfort`)
   2b. **jeden MinTemp-Eintrag** (`evaluate_mindesttemp` → Liste)
   2c. `Batterie` (`evaluate_batterie`)
   3. `Zeitfenster` (`evaluate_zeitfenster`)
   4. `Abweichung` (`evaluate_abweichung`)
   5. `Forecast` (`evaluate_forecast`)
   6. `AdaptivePV` (`evaluate_adaptive_pv`)
   7. `CalcStart` (`evaluate_calculated_start`)
   8. `Legionellen` (`evaluate_legionellen`)

2. **Kandidaten filtern:** `aktive_regeln = [e for e in ergebnisse if e.aktiv
   and e.einschalten is not None]`. Ist die Liste leer → Rückgabe
   `(None, ergebnisse)` = „Keine Regel aktiv" → Kompressor wird mit der
   Standard-Abschaltlogik gefahren (siehe Kap. 4).

3. **`solar_stale`-Pause** (Solardaten veraltet, `_solar_daten_veraltet`):
   Die Regeln `Einspeisung`, `Batterie`, `AdaptivePV`, `Zeitfenster`, `Forecast`
   und alle `PV_*`-Regeln werden **pausiert** (aktiv=False, einschalten=None,
   Grund „Solar-Daten veraltet -> Regel pausiert"). **Bewusst NICHT** pausiert:
   Notfallschutz, `CalcStart` (Komfortgarantie mit Netz-Fallback), Komfort und
   Abweichung. Bei CalcStart wird nur die PV-Quelle verworfen, nicht die
   Garantie; MinTemp ist derzeit ohne Einträge.

4. **Sortieren & Gewinner wählen:** `aktive_regeln.sort(key=prioritaet,
   reverse=True)`; `gewinner = aktive_regeln[0]` → die **höchstpriore Regel mit
   klarer Entscheidung** gewinnt.

5. **Notfallschutz (Prio 110) greift von selbst:** Da er die höchste Priorität
   hat, braucht es keinen manuellen Override mehr. Der frühere Spezialfall
   („Komfort-`NOTFALL` überschreibt Wochenende") ist entfernt – der Schutzleiter
   gewinnt über alle Sperren allein über die Prioritäten-Kaskade.

> Details zu jeder Regel siehe **Kap. 5** – die Tabellen dort enthalten
> EIN-/AUS-/Weiterlauf-Bedingungen, Hysteresen und Konfig-Schlüssel.

### 3.4 Orchestrierung in `determine_mode_and_setpoints` (`priority_control_logic.py`)

Vor dem Regel-Aufruf passiert:

1. **Effektive Config** (tiefe Kopie, Offsets je Bedienmodus, s. Kap. 2):
   - Bademodus: globales und etappenweises `calculated_start.solltemperatur_c`
     um 3,0 K erhöhen; `tmax_c` bleibt unverändert
   - Urlaubsmodus: keine Sollwert-Änderung; die eigene Regel unmittelbar unter
     dem Notfallschutz (Standard Prio 109) wird in der Regel-Engine bewertet
   - Sommer-Modus: `wende_sommer_offset_an(effektive_config)` (CalcStart-Ziele
     −3 K, PV-Ausschaltpunkte −2 K)
2. **Forecast-Werte** aus `state.solar` für die Regeln:
   - `forecast_wh_qm` = **morgen**-Prognose (Forecast/AdaptivePV)
   - `forecast_today_wh` = **heute**-Prognose (CalcStart)
3. **LearningEngine-Update**: Heizzyklen, Zapfungen, Solar-Tracking
   (nur wenn `learning_engine` übergeben wurde).
4. **Lernparameter lesen** (mit Defensiv-Fallbacks, wenn Methoden fehlen):
   - `gelernte_rate_unten` / `gelernte_rate_gesamt` (Heizraten °C/h)
   - `gelernte_zielzeit` (Zapf-Zielstunde, default `calculated_start.target_uhr`)
   - `gelerntes_abendfenster` / `gelerntes_morgenfenster(+Bonus)`
   - `fc_ratio` (Forecast-Kalibrierung, default 1.0)
   - `surplus_profil` (Surplus-Stundenprofil, default None)
   - `recent_usage_events` (default [])
5. **CalcStart-Konflikt-Guard**: einmalig warnen/loggen, wenn die CalcStart-
   Zielzeit innerhalb/hinter der Nachtsperre liegt (Regel wird sonst stumm).
**Nach dem Gewinner**:

7. `state.control.active_rule_name` / `active_rule_sensor` setzen; `regelfuehler`
   aus `grund`/`name` der Gewinner-Regel abgeleitet (unten/mittig/oben).
8. **Setpoints** über `_extract_einschaltpunkt` / `_extract_ausschaltpunkt`
   **aus der effektiven Config** extrahieren (Wichtig: sonst würden die
   Bad-/Urlaubs-Offsets in der Anzeige fehlen) und in
   `state.control.aktueller_einschaltpunkt` / `aktueller_ausschaltpunkt`
   eintragen. Bei `einschalten=False` wird der Einschaltpunkt auf
   `max(eps, ausp)` angehoben, damit kein Neu-Einschalten erfolgt.
9. `state.control.komfort_aktiv` setzen (für UI), `solar_ueberschuss_aktiv`
   = `pv_leistung >= min(pv_schwelle aller PV-Regeln)`.
10. **Rückgabe-Dict:**
    ```python
    { "modus": gewinner.name if gewinner else "Keine Regel aktiv",
      "einschaltpunkt", "ausschaltpunkt", "regelfuehler",
      "solar_ueberschuss_aktiv", "soll_einschalten", "gewinner_ergebnis",
      "alle_ergebnisse" }
    ```
11. **Wechsel-Debounce + Schaltverzug** (`_gewinner_debounce`): Ein Modus-
    Wechsel wird erst nach **2 aufeinanderfolgenden identischen Bewertungen**
    bestätigt (verhindert Pendeln an scharfen Kanten, z.B. Batterie-EIN
    42,0 °C vs. Komfort-AUS). **`soll_einschalten` wird erst an die Hardware
    übergeben**, wenn der Gewinner-Wechsel per Debounce bestätigt ist –
    bis dahin gilt die letzte bestätigte Schaltempfehlung
    (`state.control._soll_einschalten_bestaetigt`). Nur bestätigte Wechsel
    setzen `previous_modus` und zählen für den Taktschutz (`_track_wechsel`).
12. **Entscheidungslog** (`entscheidungs_log.jsonl`, JSON-Lines): pro Zyklus ein
    Eintrag (Gewinner, Grund, soll_einschalten, Kompressor-Status, PV, SOC,
    Temperaturen) – nie blockierend, Fehler werden nur gedebuggt. Das Log
    rotiert bei 8 MB je Generation (`.old.1`…`.old.7`); die Detailansicht
    (Manager-Option 15) reicht 8 Tage zurück, der Lese-Deckel liegt bei
    20.000 Zeilen.

### 3.5 Die Schaltentscheidung (`handle_compressor_on`/`handle_compressor_off`)

`main.run_logic_step` übernimmt `soll_einschalten` (bereits debounce-bestaetigt)
in `state.control._soll_einschalten` und ruft je nach Kompressor-Status:

**`handle_compressor_off`** (Kompressor läuft):
1. **Überhitzungsschutz** (harte Abschaltung): `t_oben >= ueberhitzung_c`
   (Standard 58 °C; während Legionellen dynamisch auf `legionellen_max_temp_c`)
   → sofort AUS, `force=True`, `blocking_reason` setzen.
2. **Boiler-Maximum** (hart, bricht Mindestlaufzeit): Bezugsfühler
   (`sicherheit.boiler_max_fuehler`, **Standard/Deployment `unten`** – die
   Größe, nach der alle Heizregeln steuern; der obere Bereich wird über
   `ueberhitzung_c` geschützt) ≥ `sicherheit.max_temp_c` (Standard 48 °C) → AUS;
   Wiedereinschalten erst, wenn Fühler ≤ `max_temp_c - boiler_max_hysterese_k`
   (Standard 46 °C); setzt `boiler_max_blockiert`.
   **Legionellen-Nachlauf:** Während der Fahrt *und* `legionellen_nachlauf_min`
   (Standard 180 min) danach wird das Limit auf `legionellen_max_temp_c`
   (65 °C) angehoben — nach der Prophylaxe ist der Boiler bewusst sehr heiß.
3. **Keine Regel aktiv / Regel sagt AUS:** `_soll_einschalten == False` → sofern
   die **Mindestlaufzeit** (`zyklus.mindestlaufzeit_minuten`, Standard 60 min)
   erreicht ist, wird ausgeschaltet. `regel_name` unterscheidet im Log
   „Regel X sagt AUS" von „Keine Regel aktiv".

**`handle_compressor_on`** (Kompressor aus):
1. **Boiler-Max-Kühlphase:** `boiler_max_blockiert` aktiv → erst wieder EIN,
   wenn der Bezugsfühler ≤ Wiederein-Schwelle abgekühlt ist.
2. **Ein-Sperre in Limitnähe:** Bezugsfühler ≥
   `max_temp_c - boiler_max_ein_abstand_k` (Standard 48 − 3 = 45 °C) → kein
   Start (verhindert Kurzlauf am Limit).
3. **Taktschutz** (Kap. 4.5): zusätzliche Mindestpause verlängern.
4. **Neustartsperre** (Kap. 4.6): `restart_lockout_until` in der Zukunft → keine
   Aktion, Grund im `blocking_reason`.
5. **Mindestpause** (`zyklus.mindestpausenzeit_minuten`, Standard 30 min) prüfen.
6. **Stop-Bedingung:** Regelfühler der aktiven Regel ≥ Ausschaltpunkt → kein Start
   (`blocking_reason="Zieltemp erreicht"`).
7. Sonst: Einschalten (`set_kompressor_status(True)`) und Verifizierungs-
   Startwerte (t_verd/t_unten) für die Kompressor-Verifikation speichern.

### 3.6 Setpoint-Extraktion (`_extract_einschaltpunkt` / `_extract_ausschaltpunkt`)

Die Setpoints werden **nicht von der Engine berechnet**, sondern pro
Gewinner-Regel aus deren Konfiguration abgeleitet (Anzeige + Abschaltung):

| Regel | Einschaltpunkt | Ausschaltpunkt |
|---|---|---|
| `PV_*` | `pv_regel.einschalten_bei_c` (42) | `pv_regel.ausschalten_bei_c` (48) |
| `Komfort` | `komfort.komfort_einschalten_bei_c` (38) | `komfort.ausschalten_bei_c` (42) |
| `Zeitfenster` | `zeitfenster.max_temp_fuer_einschalten_c` (44.5) | dito |
| `Abweichung` | `soll − einschalten_bei_abweichung_k` (42−4,9≈37,1) | `soll − ausschalten_bei_abweichung_k` (42−0=42) |
| `Forecast` | `forecast.t_vorheiz_ab_c` (42) | `forecast.tmax_c` (48) |
| `AdaptivePV` | `adaptive_pv.base_threshold_watt` (300 W) | `adaptive_pv.tmax_c` (48) |
| `CalcStart` | `calculated_start.solltemperatur_c` (42) | `calculated_start.tmax_c` (48) |
| `MinTemp-*` | `eintrag.min_temp_c` (42) | ohne PV 42; mit bestätigter PV bis `solarziel` (max. 48) |
| `Batterie` | `batterie.einschalten_bei_c` (41) | `batterie.ausschalten_bei_c` (42) |
| `Einspeisung` | `ausschalten_bei_c − 6.0` (42, Anzeige-Wert) | `einspeisung.ausschalten_bei_c` (48) |
| `Legionellen` | `target_temp_c − 5.0` (55, Anzeige-Wert) | `legionellen.legionellen_max_temp_c` (65) |
| Default | `sicherheit.max_temp_c` (48) | `sicherheit.max_temp_c` (48) |

(Werte in Klammern = Defaults aus `json_config.py` / `wp_steuerung_parameter.json`)

**Zieltrennung:** Ohne bestätigte PV bleiben Abweichung, Forecast, CalcStart und
MinTemp bei **42 °C**. Eine nutzbare PV-Quelle darf einen laufenden Wunsch bis zum
kleinsten konfigurierten Solarziel, höchstens **48 °C**, verlängern. Batterie und
Netz bauen bewusst keinen Solarbuffer über 42 °C auf.

### 3.7 Die wichtigsten Quellen-Helfer

**`_energiequelle_ok(feedin, soc, pv_min_watt, soc_min_prozent, max_netzkauf_watt)`**
– „Strom-Priorität: PV direkt > Batterie > Netz":
```python
if feedin >= pv_min_watt:                          # echte PV-Einspeisung
    return True
return soc >= soc_min_prozent and feedin >= max_netzkauf_watt  # volle Batterie, kein Netzkauf
```

**`_energiequelle_mit_grund(...)`** – dieselbe Logik, aber mit lesbarem Grund für
Regel-Logs („PV 1234W >= 50W", „Batterie SOC 92% >= 90%", „SOC 41% < 90%").

**`_forecast_quelle_ok(...)`** – fürs Vorheizen (Forecast-Regel): erlaubt Netz nur,
wenn `vorheiz_netz_erlaubt=True` gesetzt ist; sonst `_energiequelle_mit_grund`.

**`_mittagstief_stunden(...)`** – **Mittagsstromtief**: Stunden mit hohem
Haushaltsstrom-Verbrauch (Kochen) zwischen jetzt und Zielzeit aus dem gelernten
Profil; liefert Anzahl + Label (z. B. „Mittagsstromtief 12-13 Uhr").
Abgrenzung: Das sind **nicht** die Zapfungen (Warmwasser) – die laufen als
eigener Lerntrack. Der Funktionsname ist historisch gewachsen.

---

## 4. Automatische Sperren & Schutzfunktionen

Unabhängig von der Regel-Auswahl greifen folgende Zustände (blockieren
Einschaltungen bzw. erzwingen Abschaltungen):

| Funktion | Wirkung | Parameter (Default) |
|---|---|---|
| **Nachtsperre** | Keine Einschaltungen 19–8 Uhr; Ausnahmen: Notfallschutz, MinTemp mit `nachtsperre_ueberschreiben=true`, Abweichung bei Bademodus | `sicherheit.nachtsperre_start/ende` (19/8) |
| **Wochenende-Sperre** | Sa/So vor `fruehestens_uhr` keine Einschaltungen (Regel Prio 100, blockierend); Ausnahme: Notfallschutz (Prio 110) | `wochenende.fruehestens_uhr` (9) |
| **Boiler-Maximum** | Hartes AUS, wenn Bezugsfühler ≥ `max_temp_c`; Wiederein erst ≤ `max_temp_c − hysterese`; + kein EIN in Limitnähe (< `ein_abstand`) | `sicherheit.*` (48 / 2.0 / 3.0) |
| **Überhitzungsschutz** | Sofort-Abschaltung bei `t_oben ≥ ueberhitzung_c`; Warnung ab `max_temp_c + 2`. **Legionellen-Bypass:** Während aktiver Legionellenfahrt wird `ueberhitzung_c` dynamisch auf `legionellen_max_temp_c` angehoben | `sicherheit.ueberhitzung_c` (58) / `legionellen.legionellen_max_temp_c` (65) |
| **Kompressor-Verifikation** | Nach dem EIN wird geprüft, ob t_verd/t_unten plausibel fallen/steigen; sonst Fehler + Neustartsperre | `main.py` |
| **Neustartsperre** | Nach Verifizierungsfehler keine Neueinschaltung für X Minuten | `setze_neustartsperre(minuten=10)` |
| **Taktschutz** | Echte Hardware-Schaltvorgänge werden separat von reinen Gewinnerwechseln gezählt; erst `max_wechsel_pro_stunde` löst die Zusatzpause aus | `taktschutz.*` |
| **Mindestlaufzeit** | Laufender Lauf wird nicht vor Ablauf unterbrochen (außer Sicherheit/Boiler-Max). **PV-Läufe** (von `PV_*`/`AdaptivePV`/`Einspeisung` gestartet) dürfen nach Ablauf der Hardware-Schutzzeit `pv_min_laufzeit_minuten` (10–15 min) bei PV-Einbruch abschalten – ohne 60 min Netzbezug zu erzwingen | `zyklus.mindestlaufzeit_minuten` (60) / `zyklus.pv_min_laufzeit_minuten` (10) |
| **Mindestpause** | Kein Neustart vor Ablauf nach dem AUS | `zyklus.mindestpausenzeit_minuten` (30) |
| **Solar-stale** | PV-/Batterie-/Forecast-/AdaptivePV-Regeln pausieren bei fehlendem/ungültigem Zeitstempel oder nach 15 min ohne Solax-Daten. CalcStart bleibt als Komfortgarantie aktiv; veraltete PV-Werte werden nur als Quelle verworfen | `SOLAR_DATA_STALE_THRESHOLD_MIN` |
| **Forecast-stale** | Nach 12 h ohne erfolgreichen Open-Meteo-Abruf werden alle prognoseabhängigen Felder neutralisiert; Status/Log enthalten `forecast_stale` und `forecast_age_s` | `FORECAST_MAX_AGE_HOURS` |
---

## 5. Die Regelbausteine im Detail

Die Prioritäten-Engine besteht aus **13 Regeln** (bzw. Regel-Gruppen). Nachfolgend
jede Regel mit Priorität, Zweck, Eingangsgrößen, Bewertungslogik (in der
Reihenfolge der Prüfungen im Code!), Hysterese, Nachtsperren-Verhalten und
Konfigurationsschlüsseln.

> **Aktuelle Prioritäten-Kaskade (glatt):**
> `110 Notfallschutz → 100 Wochenende → 90 Legionellen → 85 Einspeisung →
> 78 AdaptivePV / PV_unten / PV_mitte (Fallback) → 75 Batterie → 65 MinTemp →
> 60 Komfort → 57 Forecast → 53 Zeitfenster → 47 Abweichung`

> Die **Konfig-Werte** in Klammern sind die Defaults/aktuellen Werte aus
> `wp_steuerung_parameter.json` bzw. `json_config.py`. Regel-Evaluatoren sind in
> `priority_control.py` implementiert.

---

### 5.1 Notfallschutz (Prio 110) – Reiner Schutzleiter

- **Zweck:** Aus dem früheren Komfort-Notfall ausgekoppelter, eigenständiger
  Schutzleiter für die Brauchwasser-Mindesttemperatur. Sinkt die Nutz-
  Wassertemperatur unter `einschalten_bei_c` (36 °C), wird **ohne Workaround
  vor allen Sperren** eingeschaltet (Wochenende, Nachtsperre – nichts kann ihn
  blockieren).
- **Eingänge:** `temp_dict`, `kompressor_ein`, `notfall_aktiv` (aus
  `state.control.notfall_aktiv`).
- **Fühler:** `temperaturfuehler` im Deployment explizit auf **`oben`** gesetzt.
  `auto` (Default) = **oben** → **mittig** → **unten** (erster gültiger),
  `alle` = kältester Fühler.
- **Logik** (`evaluate_notfallschutz`):
  1. Config inaktiv → inaktiv.
  2. Fühler nach Strategie auswählen; keiner verfügbar → inaktiv.
  3. `temp <= einschalten_bei_c` (36) → `EIN` (`NOTFALLSCHUTZ`).
  4. `notfall_activ and kompressor_ein and temp >= ausschalten_bei_c` (38) →
     `AUS` (Hysterese beendet den **eigenen** Notfall-Lauf).
  5. `notfall_activ and kompressor_ein` (Fühler im Band) → `EIN` (läuft weiter).
  6. Sonst → `einschalten=None` (**stumm** – blockt andere Regeln nie).
- **Besonderheiten:**
  - Kein Nachtsperren-/Wochenende-/Urlaubs-Check nötig – die **Priorität 110**
    gewinnt gegen alle Sperren (früher: Spezialfall in `bewerte_alle_regeln`).
  - Die Abschaltung nach der Notfall-Heizung erfolgt über den normalen Setpoint
    (`ausschalten_bei_c` = 38 °C, via `_extract_ausschaltpunkt`).
  - ⚠️ **Die Hysterese ist zustandsgebunden (Fix 28.09.2026):** Schritte 4/5
    greifen nur, wenn `notfall_activ` gesetzt ist – d. h. der laufende Zyklus
    wurde vom Notfallschutz gestartet. Vor dem Fix reichte `kompressor_ein`:
    bei `oben 57.8 °C` lieferte der Notfallschutz (Prio 110) dann dauerhaft
    „Hysterese → AUS" und würgte im 10-s-Takt jeden Start einer niedrigeren
    Regel (Komfort Prio 60, Abweichung Prio 47) wieder ab.
    `notfall_activ` wird gesetzt in `handle_compressor_on`
    (`start_regel == "Notfallschutz"`) und in `set_kompressor_status`
    beim Abschalten gelöscht.
- **Konfig:** `notfallschutz.{aktiv (true), prioritaet (110),
  einschalten_bei_c (36.0), ausschalten_bei_c (38.0), temperaturfuehler (oben)}`.

---

### 5.2 Wochenende (Prio 100) – Blockier-Regel

- **Zweck:** Am Wochenende (Sa/So) soll vor einer definierten Uhrzeit nicht
  geheizt werden.
- **Eingänge:** `now` (Wochentag/Stunde).
- **Logik** (`evaluate_wochenende`):
  1. Regeln deaktiviert (`wochenende.aktiv=false`) → inaktiv.
  2. Kein Wochenende → inaktiv („Kein Wochenende").
  3. Wochenende **und** `now.hour < fruehestens_uhr` → `aktiv=true`,
     `einschalten=false` (**blockiert alles andere**, höchste Priorität).
  4. Wochenende ab `fruehestens_uhr` → `aktiv=true`, `einschalten=None`
     (Freigabe: andere Regeln dürfen entscheiden).
- **Nachtsperre:** – (nicht relevant für die Regel selbst, wirkt formal über die
  anderen Regeln).
- **Besonderheiten:** Prio 100 ist die höchste *blockierende* Regel; nur
  der Notfallschutz (Prio 110) liegt darüber (Kap. 3.3, Punkt 5).
  Die Legionellen-Regel (Prio 90) holt ihre Fahrt nach der Sperre nach
  (siehe 5.3).
- **Konfig:** `wochenende.aktiv` (true), `wochenende.fruehestens_uhr` (9),
  `wochenende.prioritaet` (100).
---

### 5.3 Legionellen (Prio 90) – Legionellenprophylaxe

- **Zweck:** Einmal pro Kalenderwoche das Warmwasser auf ``target_temp_c``
  (60 °C) erhitzen, um Legionellenbildung im Boiler zu verhindern.
  **NUTZERANFORDERUNG 25.10.2026:** Das **einmalige** Erreichen von 60 °C
  unten genügt. Danach wird **nicht weitergeheizt**; es läuft nur noch eine
  **Halteprobe** von ``probezeit_minuten`` (Standard **10 min**), in der
  ``probezeit_min_temp_c`` (Standard **55 °C**) unten nicht unterschritten
  werden darf. Die frühere 30-min-Haltephase bei laufender Heizung (bis
  65 °C) ist entfallen.
- **Eingänge:** `temp_dict["unten"]`, `now`, `legionellen_aktiv`,
  `legionellen_last_done`, `legionellen_started_at`, `kompressor_ein`.
- **Planung (in `main.py`, nach dem Forecast-Update):**
  - Nur relevant, wenn die Prophylaxe in der **aktuellen Kalenderwoche** noch
    nicht durchgeführt wurde (`legionellen_last_done`).
  - Sucht den **besten Tag** zwischen `bevorzugter_tag` (Standard **4** =
    Donnerstag) und `letzter_tag` (Standard **6** = Sonntag), ausgehend vom
    heutigen Wochentag.
  - Auswahl nach PV-Prognose: Der Alternativ-Tag gewinnt, wenn seine Prognose
    um ≥ `erforderliche_wh_qm` (800 Wh/m²) besser ist als der bevorzugte Tag
    **oder** ≥ `pv_prognose_schwelle_gut` (2000 Wh/m²) erreicht und der
    bevorzugte Tag das nicht tut (Legionellenerwärmung soll möglichst mit
    PV-Strom laufen).
  - Ergebnis: `legionellen_planned_day` / `legionellen_planned_time` (API-Anzeige).
- **Logik** (`evaluate_legionellen`):
  1. Config inaktiv → inaktiv.
  2. `t_unten` fehlt → inaktiv.
  3. **Nachtsperre** (`sicherheit.nachtsperre_start`..`nachtsperre_ende`,
     Standard 19–8 Uhr) → inaktiv (`einschalten=None`, Grund
     „Nachtsperre aktiv … pausiert"), **auch für eine laufende Fahrt**.
     Siehe „Nachtsperre / Fortsetzung am nächsten Tag" unten.
  4. **Prophylaxe läuft bereits** (`legionellen_aktiv=true`):
     - `legionellen_target_reached_at` ist **nicht** gesetzt und
       `t_unten < target_temp_c` → `EIN` („heize weiter").
     - `t_unten >= target_temp_c` und Ziel noch nicht erreicht → `AUS`:
       Das Heizen stoppt **sofort** beim einmaligen Erreichen des Ziels.
     - `legionellen_target_reached_at` gesetzt (Halteprobe läuft):
       - `t_unten < probezeit_min_temp_c` (55 °C) → `EIN` (Halteprobe
         unterbrochen, erneut auf Ziel heizen).
       - sonst bis Ablauf der `probezeit_minuten` → `AUS`
         („Halteprobe laeuft noch"), danach `AUS`
         („Halteprobe abgeschlossen").
     - Während der Halteprobe ist der Kompressor aus; es wird **nicht**
       weitergeheizt. Für den Ziel-Stopp gilt die normale Mindestlaufzeit
       nicht (`_effektive_mindestlaufzeit` liefert für „Legionellen" 0).
  5. **Neue Prophylaxe:**
     - Bereits in dieser Kalenderwoche erledigt → inaktiv.
     - Nur **exakt zur Startzeit** (`now.hour == start_h` und
       `now.minute >= start_m`) aktiv; sonst inaktiv.
     - Kompressor läuft bereits → `einschalten=None` (warte auf Abschluss).
     - PV-Erzeugung oder ausreichend entladene Batterie muss vorhanden sein.
     - Sonst → `EIN`.
- **Lifecycle (in `run_logic_step`):** Bei `EIN` wird `legionellen_aktiv=true`,
  `legionellen_started_at=jetzt` und der Temperatur-Override
  `legionellen_max_temp_c` (65 °C) gesetzt. Erreicht `t_unten` das Ziel, wird
  `legionellen_target_reached_at` gesetzt (Start der Halteprobe) und das
  Heizen beendet. Der zugehörige Hardware-Stopp wird von
  `_beende_legionellenlauf_if_needed` **nicht** als Abbruch gewertet: Der
  Lifecycle bleibt aktiv, der Plan bleibt stehen. Erst wenn die Halteprobe
  (`probezeit_minuten` mit `t_unten >= probezeit_min_temp_c`) abgelaufen ist,
  wird `legionellen_last_done=heute`, `legionellen_aktiv=false`, Override
  gelöscht und die Telegram-Erfolgsmeldung gesendet. Fällt die Temperatur
  während der Probe unter 55 °C, wird der Zielzeitstempel verworfen und
  erneut auf 60 °C geheizt. Ohne Zielerreichung (z. B. an der Nachtsperre) →
  Abbruch als `legionellen_unvollstaendig`; Plan und Nachversuch bleiben
  erhalten.
- **Zeitlimit (`legionellen.max_duration_hours`):** Notausstieg gegen einen
  endlos laufenden Lauf, **nicht** die Regelgrenze – die Fahrt endet am
  Boiler-Maximum (65 °C) bzw. am Ziel + Probezeit. Standard **24 h**, `0` hebt
  das Limit ganz auf. Nutzeranforderung 16.10.2026: Das alte 8-h-Limit brach
  eine Fahrt bei unten 55,9 °C (Ziel 60 °C, Start bei 23,6 °C → 4 °C/h) ab,
  die kurz vor dem Ziel stand. Ein Abbruch am Limit gilt wie jeder Abbruch vor
  dem Ziel als `legionellen_unvollstaendig`: Plan bleibt stehen, Nachversuch
  ist zulässig (vorher fiel die Prophylaxe für die ganze KW still aus).
- **Abschluss ist persistent (Befund 31.10.2026):** `legionellen_last_done`,
  `legionellen_wochennummer` und `legionellen_end_time` wurden bisher nur im
  RAM gehalten. Nach einem Service-Neustart (Deploy/OOM) war das Wochen-Gate
  in `evaluate_legionellen` (`Bereits in KW 44 durchgefuehrt`) damit
  wirkungslos — im Log 30./31.10.2026 heizte die Prophylaxe am Samstag
  erneut auf 60 °C, obwohl sie am Freitag abgeschlossen war (Neustart mit
  `rev` e9e60d1 → 67adf23). Der Abschluss wird deshalb atomar in
  `legionellen_zustand.json` gespeichert (`legionellen_zustand.save_abschluss`)
  und beim Start über `load_abschluss` wieder geladen; ein *Abbruch*
  (`legionellen_unvollstaendig`) lässt den gespeicherten Abschluss unberührt.
  Zukunftsdatums-Werte (verdrehte Uhr) und unlesbare Dateien werden
  verworfen.
- **Nachtsperre / Fortsetzung am nächsten Tag (Nutzeranforderung 23.10.2026):**
  Die Prophylaxe hält sich an die Nachtsperre wie jede andere Regel — auch
  eine **laufende** Fahrt. Mit Sperrenbeginn (19 Uhr) liefert die Regel
  `einschalten=None`; der Kompressor geht über die normale Abschaltlogik aus
  (Mindestlaufzeit bleibt als Hardware-Schutz wirksam). Der Hardware-Stopp
  merkt den Lauf über `_beende_legionellenlauf_if_needed` als
  `legionellen_unvollstaendig` vor:
  - Der **Plan bleibt stehen** (kein „Kalenderwoche ausgefallen").
  - Das Flag wird **persistiert** (`legionellen_plan.json`, Feld
    `legionellen_unvollstaendig`) — der Nachversuch übersteht einen
    Service-Neustart.
  - Am nächsten Tag überspringt der Nachversuch Wochentags-Gate,
    Startfenster und einen später geplanten PV-Termin. Er startet, sobald
    die Quelle (PV/Batterie) verfügbar ist und die Nachtsperre endet.
  - Erst der erfolgreiche Abschluss (Ziel + Probezeit) löscht das Flag.
  Damit gilt: Was an einem Tag nicht fertig wird, wird am nächsten Tag
  fortgesetzt statt verworfen.
- **Wochentags-Gate (Start nur Freitag–Sonntag):** Die Prophylaxe startet
  **nur** an einem der erlaubten Tage (`bevorzugter_tag`..`letzter_tag`,
  Standard **Freitag 4 – Sonntag 6**), und zwar am **geplanten besten
  Forecast-Tag** (`state.legionellen_planned_tag`, aus `check_periodic_tasks`
  gesetzt). An allen anderen Wochentagen (z.B. Mittwoch/Donnerstag) bleibt die
  Regel stumm (`einschalten=None`) – es startet also nie an einem falschen Tag.
- **Wochenende (Prio 90 < 100):** Am Sa/So blockt die Wochenende-Sperre Starts
  vor `fruehestens_uhr` (9 Uhr). Die Regel haelt das Startfenster flexibel
  offen, bis die Sperre endet, und holt die Fahrt danach nach
  (Startfenster bis `spaeteste_start_uhr`, Standard 16 Uhr).
- **Überhitzungs-Bypass:** Während der aktiven Legionellenfahrt wird
  `ueberhitzung_c` dynamisch auf `legionellen_max_temp_c` (65 °C) angehoben
  (erkannt über `legionellen_aktiv` **oder** `legionellen_temp_override`).
- **Konfig:** `legionellen.{aktiv (true), prioritaet (90), target_temp_c (60),
  legionellen_max_temp_c (65), bevorzugter_tag (4), letzter_tag (6),
  start_uhr (8), spaeteste_start_uhr (16), max_duration_hours (24; 0 = kein
  Zeitlimit), probezeit_minuten (10), probezeit_min_temp_c (55),
  erforderliche_wh_qm (800), pv_prognose_schwelle_gut (2000)}`.
- **Kompressor-Verifizierung im Legionellenmodus (seit 3.4):** Der untere
  Fuehler saettigt am oberen Boilerende (Nettorate ~0,5 °C/h < der 0,2-K-
  Schwelle). Solange `legionellen_temp_override` gesetzt ist, genuegt daher
  der **Verdampfer-Abfall** als Betriebsbeweis (Konstante
  `LEGIONELLEN_VERIFY_NUR_VERDAMPFER`) – der Fehlalarm vom 11.09.2026
  (10-min-Neustartsperre) entfaellt. Echte Kompressor-Stillstaende (kein
  Verdampfer-Abfall) werden weiterhin erkannt.

---

### 5.4 Einspeisung (Prio 85) – PV-Shaping am Netzlimit

- **Zweck:** Heizen, wenn die PV-Einspeisung die Einspeisegrenze erreicht
  (Standard **7500 W**). Der Strom wäre sonst gedrosselt worden → quasi gratis.
- **Eingänge:** `feedin_watt`, `temp_dict[temperaturfuehler]`, `kompressor_ein`,
  `now_hour`.
- **Logik** (`evaluate_einspeisung`):
  1. Config inaktiv → inaktiv.
  2. Nachtsperre → inaktiv (nachts keine PV-Einspeisung).
  3. Sensor fehlt → inaktiv.
  4. `temp >= ausschalten_bei_c` (48) → `AUS` (Ziel erreicht).
  5. **Weiterlauf:** Kompressor läuft **und** `feedin >= weiterlauf_ab_watt`
     (6500 W) → `EIN` (Weiterlauf bis Ausschaltpunkt). Der Abschlag von
     7500 → 6500 W kompensiert den Eigenverbrauch der WP (~600 W), der die
     Einspeisung beim Start einbrechen lässt und sonst Flattern verursachen
     würde.
  6. **Neustart** (`feedin >= einspeisegrenze_watt`, 7500 W) – aber nur, wenn
     der Regelfühler **unter** `einschalten_bis_c` (43 °C) liegt und der obere
     Fühler **unter** `oben_max_start_c` (55 °C). Sonst `None` („warte") bzw.
     `AUS` („Speicher oben voll"). Vorher startete die Regel bei unten 44,9 °C
     und der Zyklus riss nach 9 min am 48-°C-Maximum ab (Befund Okt. 2026).
     Während einer Legionellenfahrt gilt das Hygieneziel – die beiden Grenzen
     greifen dann nicht.
  7. Sonst → `einschalten=None` (keine Aktion).
- **Konfig:** `einspeisung.{aktiv (true), prioritaet (83),
  einspeisegrenze_watt (7500), weiterlauf_ab_watt (6500),
  temperaturfuehler (unten), ausschalten_bei_c (48), einschalten_bis_c (43),
  oben_max_start_c (55)}`.

---

### 5.5 CalcStart (Prio 82) – Berechneter Start zur Zielzeit

- **Zweck:** Berechnet, wann der Kompressor spätestens starten muss, damit zur
  Abend-Zapfzeit genügend warmes Wasser bereitsteht – möglichst mit PV.
  Bei verlässlicher Lernung ist die wirksame Zielzeit
  **gelernte Zapfzeit − `ziel_vorlauf_h`** (Standard/Live 1,0 h) – für
  Mittag (Band 11–17 Uhr) wie für Abend (16–24 Uhr). Ohne verlässliche
  Lernung bleibt die jeweilige Etappen-Zielzeit (`Mittag.ziel_uhr` 12:00 bzw.
  `Abend.ziel_uhr` 18:00) der Rückfall; der globale `target_uhr`-Wert
  (Live 18) gilt nur ohne Etappe/Override.
- **Eingänge:** `temp_dict`, `now_hour/minute`, `forecast_today_wh_qm`
  (heute-Prognose), gelernte Heizraten/Zielzeit, `feedin_watt`, `soc`,
  `fc_ratio`, `surplus_profile`.
- **Logik** (`evaluate_calculated_start`):
  1. Config inaktiv → inaktiv.
  2. Nachtsperre → inaktiv (mit Konflikt-Hinweis, wenn die Zielzeit innerhalb/
     hinter der Sperre liegt – dann kann die Regel NIE feuern).
  3. `temp_unten` fehlt → inaktiv. `mittig`/`oben` sind optional: ohne sie
     entfällt die Speicher-Simulation, die Regel rechnet mit gelernten Raten
     weiter.
  4. `temp_unten >= tmax_c` (48) → `AUS` (Ziel bereits erreicht).
  5. Die wirksame Zielzeit wird einmal bestimmt: verlässliche Zapfzeit
     minus `ziel_vorlauf_h`, sonst konfigurierte Rückfall-Zielzeit (ohne
     Abzug). Liegt sie hinter dem Nachtsperren-Beginn, kappt
     `calcstart_wirksame_zielzeit` sie auf den Sperrenbeginn.
     `current_time >= wirksame Zielzeit` → inaktiv („Nach Zielzeit”) –
     **Ausnahme Prio 3:** Bei sehr deutlichem Defizit am Etappen-Fühler
     (≥ 8 K oder unter `notfall_unten_c`; Mittag misst `mitte`, Abend
     `unten`) **und** freigegebener Quelle / Netzfallback startet ein
     begrenzter Fallback („begrenzter Fallback”). Kleine Restdefizite
     bleiben ohne Start (keine Dauerstarts bei falsch gelernter
     Zielzeit; die Abweichungs-Regel ist in der ausgelieferten Config
     deaktiviert). Im `regel_dict`/Grundtext bleiben
     `learned_zapf_hour` und `ziel_vorlauf_h` sichtbar.
  6. **Temperatur-Differenz:** `diff = max(0, soll - ist)` für unten/mittig/oben;
     `diff_gesamt` muss > 0 sein, sonst `AUS`.
  7. **Heizrate:** gelernte Rate (`learning_engine.get_learned_heating_rate`)
     oder Config-Default `heizrate_unten_c_h` (3.0 °C/h) /
     `heizrate_gesamt_c_h` (2.0 °C/h).
  8. `hours_needed = diff_unten / max(heizrate_unten, 0.1)` (+ Mittagsstromtief).
     Frische unkompensierte Zapfung (Recent-Usage, nur im Raten-Fallback):
     50 % ihres Drops werden als **Zusatzbedarf** addiert → Start wird
     vorverlagert (Prio 3; früher wurde der Bedarf gesenkt – falsches
     Vorzeichen). Die Start-Korrektur und der online gelernte
     Speichermodell-Leistungsfaktor (`speicher_leistung_faktor`) sind bei
     konfigurierten Etappen bereits im Etappenplan eingerechnet.
  9. **PV-Faktor** multipliziert den Puffer (Prognose heute × `fc_ratio`):
     stückweise linear interpoliert – ≤ 500 Wh/m² → ×0.5, 1500 → ×1.5,
     ≥ 3000 → ×2.0 (Prio 3; keine Sprünge mehr an den Schwellen).
  10. **Mittagsstromtief** (`_mittagstief_stunden`): gelernte Stunden mit hohem
      **Haushaltsstrom**-Verbrauch (Kochen; nicht Zapfungen!) zwischen jetzt und
      Zielzeit zählen nur **75 %** als Heizzeit → `hours_needed` vergrößert
      sich, Start verfrüht sich.
  11. `buffer_hours = time_left - hours_needed`;
      `effektiver_puffer = buffer_hours * pv_faktor`.
  12. **Entscheidung:**
      - **Ohne PV/Batterie und `netz_solltemperatur_c > 0` (Deployment 38 °C,
        Nutzerwunsch 28.09.2026):** Es wird *nicht* mehr auf eine Quelle gewartet.
        Statt bis 42 °C wird nur noch bis `netz_solltemperatur_c` (38 °C)
        vorgeheizt, sobald das zeitlich erreichbar ist
        (`Defizit / heizrate_unten ≤ time_left`). Das spart Netzstrom und
        hält die Zapfgarantie. `netz_einschalten_ab_k` (1.0 K) verhindert
        Starts für vernachlässigbare 0.x K. Steht in der Config `0`, gilt
        die alte Warte-Logik.
      - `buffer_hours < 0` → `EIN` („ZU SPÄT! Zeitablauf … (Notfall)") –
        garantiert die Zapf-Versorgung, notfalls ohne PV. **Ausnahme** (Befund
        15.10.2026): Stehen `oben` **und** `mitte` bereits auf Soll und fehlt
        unten weniger als `notfall_mindestdefizit_k` (1,0 K), unterbleibt der
        Start – er hätte nur einen Kurzlauf gegen das Boiler-Maximum erzeugt.
      - Quelle vorhanden **und** `effektiver_puffer < 0.5 h` → `EIN`.
      - `buffer_hours <= spaetstart_puffer_h` (0.5) → `EIN`
        („SPAETEST-START … Zapf-Garantie; Quelle: …") – ebenfalls auch ohne
        akzeptierte Energiequelle, aber erst nach der etappenweiten
        `netz_fallback_ab_uhr` (Deployment: Mittag 10:00, Abend 16:00).
      - Sonst → `None` („Puffer reicht, warte auf PV/Batterie").
- **Konfig:** `calculated_start.{aktiv (true), prioritaet (82),
  solltemperatur_c (42), target_uhr (18), ziel_vorlauf_h (1.0),
  heizrate_unten_c_h (3.0), heizrate_gesamt_c_h (2.0), tmax_c (48),
  netz_fallback_erlaubt (true), netz_fallback_ab_uhr (12),
  etappen[].ziel_uhr (Mittag 12 / Abend 18),
  etappen[].netz_fallback_ab_uhr (Mittag 10 / Abend 16),
  netz_einschalten_ab_k (1.0)}`.
- **Lernintegration:** nutzt `gelernte_zielzeit`
  (`get_learned_target_hour`: nur verlässliche Werte, sonst `None`),
  gelernte Heizraten, `fc_ratio` (Forecast-Kalibrierung) und das
  Surplus-Profil. WebApp/Status zeigen zusätzlich
  `learned_target_hour_zuverlaessig` und `learned_target_hour_wirksam`,
  dazu analog `learned_mittag_target_hour*`; die Lernkarte stellt
  Abend- und Mittags-Zapfzeit mit Zielzeit (Zapfzeit −1h, WebApp
  1.10.59 / SW v37) nebeneinander.

---

### 5.6 PV_unten (Prio 78) & 5.7 PV_mitte (Prio 78) – PV-Backup (ohne Forecast)

- **Zweck:** Heizen bei echter PV-Einspeisung über einer Schwelle – unten ab
  **500 W**, mittig ab **700 W**. Nutzt den
  „gratis"-Strom zum Aufheizen bis 48 °C.
- **Backup-Rolle (PV-Exklusivität):** `PV_unten`/`PV_mitte` (beide **Prio 78**)
  sind reines **Backup bei fehlendem Forecast**. Sobald Forecast-Daten
  vorhanden sind (`forecast_wh_qm != None`) und `adaptive_pv.exklusiv_mit_forecast`
  (true) gesetzt ist, steuert ausschliesslich **AdaptivePV**; die statischen
  PV-Regeln bleiben stumm (Grund: „PV-Exklusivitaet: Forecast vorhanden,
  AdaptivePV steuert").
- **Eingänge:** `pv_leistung`, `temp_dict[temperaturfuehler]`, `kompressor_ein`,
  `now_hour`.
- **Logik** (`evaluate_pv_regel`, für jede konfigurierte PV-Regel):
  1. Nachtsperre → inaktiv.
  2. Sensor fehlt → inaktiv.
  3. `temp >= ausschalten_bei_c` (48) → `AUS` (erst prüfen!).
  4. **Weiterlauf (PV-Shaping):** Kompressor läuft **und**
     `pv >= weiterlaufen_ab_pv_watt` (50 W) → `EIN` – so wird von der
     Einschaltschwelle bis zum Ausschaltpunkt durchgeheizt
     (z. B. 42 → 48 °C), auch durch die Hysterese-Zone.
  5. **Neustart:** `pv >= pv_schwelle_watt` **und** `temp <= einschalten_bei_c`
     (42) → `EIN`.
  6. Hysterese (`einschalten_bei_c < temp < ausschalten_bei_c`) → `None`.
  7. Sonst → `None` („Keine Bedingung erfüllt").
- **Verhalten PV_unten vs. PV_mitte:** Identische Logik, nur PV-Schwelle
  (500/700 W) und Fühler unterscheiden sich. Bei Gleichzeitigkeit gewinnt
  die zuerst konfigurierte Regel (gleiche Prio 78).
- **Konfig:** `pv_regeln[]` (Liste!) – Default-Lastdaten in
  `wp_steuerung_parameter.json`:
  - `PV_unten`: `{prioritaet: 78, pv_schwelle_watt: 500,
    temperaturfuehler: "unten", einschalten_bei_c: 42, ausschalten_bei_c: 48,
    weiterlaufen_ab_pv_watt: 50}`
  - `PV_mitte`: `{prioritaet: 78, pv_schwelle_watt: 700,
    temperaturfuehler: "mitte", …}`

---

### 5.8 Batterie (Prio 75) – Heizen mit Hausbatterie

> **Status: deaktiviert** (atterie.aktiv: false in der Projektkonfiguration).
>
> Die Mehrtages-Simulation (Analyse/sim) hat gezeigt, dass die Regel
> praktisch nie gewinnt: Sie startet erst bei unten ≤ 41 °C, während der
> Notfallschutz (Prio 110) den Speicher im Winter auf ~44–45 °C hält. In den
> Realdaten (September 2026) war das Startfenster nur in 0,65 % der Samples
> offen (9–11 und 17–18 Uhr); bei Winterwetter ist es geschlossen. Ohne
> vorherigen Start kann aber die Weiterlauf-Bedingung gar nicht greifen.
> Reaktivierung nur mit erhöhter Startschwelle **oder** höherer
> Priorität – beides ist eine bewusste Betriebsentscheidung.

- **Zweck:** Heizen, wenn die Hausbatterie voll genug ist und kein nennenswerter
  Netzbezug stattfindet (Priorität: PV direkt > Batterie > Netz).
- **Eingänge:** `soc`, `feedin_watt`, `temp_dict[temperaturfuehler]`,
  `kompressor_ein`, `forecast_wh_qm` (für dynamische Reserve), `now_hour`.
- **Logik** (`evaluate_batterie`):
  1. Config inaktiv → inaktiv.
  2. `soc` fehlt → inaktiv.
  3. Nachtsperre → inaktiv („kein Batterie-Heizen").
  4. Sensor fehlt → inaktiv.
  5. `temp >= ausschalten_bei_c` (47) → `AUS`.
  6. **Dynamische Reserve (Punkt C):** Wenn die **morgen**-Prognose ≥ 2000 Wh/m²,
     darf die Batterie tiefer entladen werden:
     `eff_min_soc = min_soc_prozent − min(entlastung_max_prozent (15),
     min_soc − min_soc_absolut (10))`.
  7. **SOC-Hysterese:** Bei laufendem Kompressor genügt
     `eff_min_soc − soc_hysterese_prozent` (2), damit ein 1 %-SOC-Ticken den
     Lauf nicht abbricht.
  8. `strom_ok = soc >= soc_schwelle and feedin_watt >= max_netzbezug_watt (−50)`.
  9. **Weiterlauf:** Kompressor läuft, `strom_ok` und `temp > einschalten_bei_c`
     (42) → `EIN`.
  10. **Neustart:** `strom_ok` und `temp <= einschalten_bei_c` → `EIN`.
  11. Sonst → `None`; die `grund`-Meldung nennt den Grund (SOC zu niedrig /
      Netzbezug zu hoch / in Hysterese).
- **Konfig:** `batterie.{aktiv (true), prioritaet (75),
  temperaturfuehler (unten), einschalten_bei_c (42), ausschalten_bei_c (47),
  min_soc_prozent (90), max_netzbezug_watt (−50), soc_hysterese_prozent (2),
  entlastung_max_prozent (15), min_soc_absolut (10)}`.

---

### 5.9 MindestTemp-* (Prio 65) – Mindest-Temperatur-Garantien

- **Zweck:** Komfort-Garantien je Fühler + Zeitfenster. Der Boiler darf zu
  definierten Zeiten nicht zu kalt sein (z. B. oben mittags ≥ 40 °C, mitte am
  Abend ≥ 42 °C zum Duschen). Liefert **einen Regel-Ergebnis pro Eintrag**
  (`evaluate_mindesttemp` → Liste).
- **Eingänge:** `temp_dict`, `now_hour`, gelernte Fenster
  (`learned_evening_window` / `learned_morning_window`), `nachtsperre_*`.
- **Logik pro Eintrag:**
  1. **Lernfenster** (`fenster_aus_lernen=true`): gelerntes Fenster wird
     übernommen, aber **geklemmt**: max. 2 h früherer Start, max. 1 h späteres
     Ende relativ zur Konfiguration; mind. 1 h Dauer. Morgen-Fenster für
     Einträge mit `start_uhr < 12`, sonst Abend-Fenster.
  2. Außerhalb des Fensters → inaktiv.
  3. Nachtsperre aktiv und `nachtsperre_ueberschreiben=false` → inaktiv
     (Garantie gilt nur BIS zum Sperren-Beginn – nachts kein Nachheizen).
  4. Sensor fehlt → inaktiv.
  5. **EIN** wenn `temp < min_temp_c` – **auch während der Nachtsperre**
     (wenn `nachtsperre_ueberschreiben=true`). Grund markiert das mit
     „[Nachtsperre ueberschrieben]".
  6. Sonst → `None` (Garantie erfüllt bei `temp >= min + hysterese_k` oder in
     Hysterese).
- **Wichtig (additiv):** Die Regel kann nur EINSCHALTEN, aber nie blockieren –
  ein explizites AUS würde mit der hohen Priorität andere Heizwünsche
  (PV/Abweichung/CalcStart) ungewollt abschneiden. Die Abschaltung nach
  einem Garantie-EINSCHALTEN übernimmt der normale Setpoint
  (`min_temp_c + hysterese_k` via `_extract_ausschaltpunkt`).
- **Aktuelle Einträge (JSON):**
  - `Mittag-Oben`: oben, `min_temp_c=40`, `start_uhr=11`, `ende_uhr=16`,
    `hysterese_k=2.0`, kein Lernen, Nachtsperre überschreiben=true.
  - `Abend-Mitte`: mitte, `min_temp_c=42`, `start_uhr=17`, `ende_uhr=22`,
    `hysterese_k=2.0`, `fenster_aus_lernen=true`,
    `nachtsperre_ueberschreiben=false` (Abend-Garantie endet mit dem
    Sperren-Beginn: nach 19 Uhr kein Nachheizen von der Garantie).
- **Konfig:** `mindest_temp.{eintraege[]}` mit Feldern `name`,
  `temperaturfuehler`, `min_temp_c`, `start_uhr`, `ende_uhr`,
  `hysterese_k`, `fenster_aus_lernen`, `nachtsperre_ueberschreiben`.

---

### 5.10 Komfort (Prio 60) – PV-Komfort (ohne Notfall)

- **Zweck:** Hält zusätzliche Wärme, **sofern genug PV verfügbar** ist. Der
  reine Notfall-Schutz (≤36 °C, auch nachts) ist in die eigenständige Regel
  **Notfallschutz** (Prio 110) ausgekoppelt – Komfort regelt nur noch den
  PV-abhängigen Komfort.
- **Eingänge:** `temp_dict` (unten), `pv_leistung`, `now_hour`.
- **Logik** (`evaluate_komfort`), Prüf-Reihenfolge:
  1. `temp_unten` fehlt → inaktiv.
  2. Nachtsperre → inaktiv („kein Komfort-Heizen").
  3. `temp >= ausschalten_bei_c` (42) → `AUS`.
  4. **Komfort-EIN:** `pv >= min_pv_fuer_komfort_watt` (50 W) **und**
     `temp <= komfort_einschalten_bei_c` (38) → `EIN`.
  5. Sonst → `einschalten=None` (keine Bedingung erfüllt).
- **Konfig:** `komfort.{prioritaet (60),
  komfort_einschalten_bei_c (38), ausschalten_bei_c (42),
  min_pv_fuer_komfort_watt (50)}`.

---

### 5.11 Forecast (Prio 57) – Vorheizen/Sparen nach Prognose

- **Zweck:** „Morgen schlecht → heute vorheizen; morgen gut → heute sparen".
  Dient der Nutzung guter Sonnentage und der Absicherung vor schlechten.
  **Quellenblinde** Regeln (Priorität vor PV-Regeln) dürfen nicht einfach mit
  Netzstrom heizen.
- **Eingänge:** `forecast_wh_qm` (morgen), `feedin_watt`, `soc`,
  `temp_dict[temperaturfuehler]` (Fallback `oben`), `now_hour`.
- **Logik** (`evaluate_forecast`):
  1. Config inaktiv → inaktiv.
  2. Keine Prognose verfügbar → inaktiv.
  3. Nachtsperre → inaktiv.
  4. Kein Sensorwert → inaktiv.
  5. **VORHEIZEN** (`forecast <= fc_schwelle_niedrig_wh` (800) und innerhalb
     `vorheiz_start_uhr..vorheiz_ende_uhr` (8–19 Uhr)):
     - `temp <= t_vorheiz_ab_c` (44) → Quellen-Check `_forecast_quelle_ok`:
       PV direkt ≥ 50 W oder Batterie voll (SOC ≥ 90 %, kein Netzkauf). Netz
       nur, wenn `vorheiz_netz_erlaubt=true`.
       - Quelle ok → `EIN`
       - Quelle nicht ok → `einschalten=None` („wartet auf Quelle" – bewusst
         STUMM, damit niedriger priorisierte Regeln wie Abweichung entscheiden
         dürfen).
     - `temp > t_vorheiz_ab_c` → `einschalten=None`.
  6. **SPAREN** (`forecast >= fc_schwelle_hoch_wh` (3000) und innerhalb
     `sparen_start_uhr..sparen_ende_uhr` (11–15 Uhr), `temp >= t_vorheiz_ab_c`)
     → `einschalten=False` (AUS/Sparen).
  7. Sonst → `einschalten=None`.
- **Konfig:** `forecast.{aktiv (true), prioritaet (57),
  fc_schwelle_hoch_wh (3000), fc_schwelle_niedrig_wh (800),
  t_vorheiz_ab_c (44), tmax_c (48), vorheiz_start_uhr (8),
  vorheiz_ende_uhr (19), sparen_start_uhr (11), sparen_ende_uhr (15),
  temperaturfuehler (unten)}`.

---

### 5.12 AdaptivePV (Prio 78) – Exklusive PV-Schwelle

- **Zweck:** **PV-Exklusivität** – sobald Forecast-Daten vorliegen, ist
  AdaptivePV die **einzige** PV-Heizregel (die statischen `PV_unten`/`PV_mitte`
  sind reines Backup bei fehlendem Forecast). Passt die benötigte
  PV-Einspeisung **dynamisch** an Boiler-Temperatur und Tagesprognose an:
  Je kälter der Boiler, desto niedriger die Schwelle
  (aggressiver heizen). Je besser die Prognose, desto höher die Schwelle
  (konservativer warten).
- **Exklusiv-Schalter:** `adaptive_pv.exklusiv_mit_forecast` (Standard `true`):
  nur wenn dieser Schalter aktiv ist, werden die statischen PV-Regeln bei
  vorhandenem Forecast stummgeschaltet.
- **Eingänge:** `pv_leistung`, `temp_dict[temperaturfuehler]` (unten),
  `forecast_wh_qm` (heute/morgen, je nach Aufruf), `kompressor_ein`, `now_hour`,
  `fc_ratio` (Kalibrierung).
- **Logik** (`evaluate_adaptive_pv`, Schwelle = `base_threshold_watt`):
  1. Config inaktiv → inaktiv.
  2. Nachtsperre → inaktiv.
  3. Sensor fehlt → inaktiv.
  4. `temp >= tmax_c` (48) → `AUS`.
  5. **Oberer-Fühler-Deckel:** `temp_oben >= oben_max_start_c` (55 °C) → kein
     Start („Speicher oben voll"). Schutz vor Starts kurz vor der Überhitzung
     (Log 12.10.2026: Start bei unten 43,9 °C, oben 57,1 °C).
  6. **Einschalt-Hysterese:** `temp >= einschalten_bis_c` (43 °C; bei sehr
     guter Tagesprognose um `sparen_hysterese_k` tiefer → 42 °C) und
     Kompressor aus → `einschalten=None` (PV-Regel mit eigener Hysterese soll
     entscheiden).
  7. **Temperatur-Anpassung:** `temp < t_aggressiv_kalt_c` (35) → Schwelle × 0.5;
     `temp < t_normal_kalt_c` (38) → Schwelle × 0.7.
  8. **Prognose-Anpassung** (`prognose_eff = forecast × fc_ratio`):
     ≥ `fc_schwelle_gut_wh` (4000) → Schwelle × 1.5; ≤ `fc_schwelle_schlecht_wh`
     (1000) → Schwelle × 0.5.
  9. `pv_leistung >= schwelle` → `EIN`; sonst `None`.
- **Konfig:** `adaptive_pv.{aktiv (true), prioritaet (78),
  exklusiv_mit_forecast (true), base_threshold_watt (300),
  temperaturfuehler (unten), tmax_c (48), t_aggressiv_kalt_c (35),
  t_normal_kalt_c (38), fc_schwelle_gut_wh (4000),
  fc_schwelle_schlecht_wh (1000), einschalten_bis_c (43),
  oben_max_start_c (55)}`.

---

### 5.13 Zeitfenster (Prio 53) – Festes Heizzeitfenster

- **Zweck:** Heizen in einem fest konfigurierten Zeitfenster, wenn genug PV und
  die Temperatur unter der Grenze liegt. Aktuell **deaktiviert** in der
  Default-Konfiguration (Standard-Reihenfolge der Engine bewertet sie trotzdem).
- **Eingänge:** `now_hour`, `pv_leistung`, `temp_dict[temperaturfuehler]`.
- **Logik** (`evaluate_zeitfenster`):
  1. Config inaktiv → inaktiv.
  2. Außerhalb des Fensters (`start_uhr..ende_uhr`) → inaktiv.
  3. `min_pv_watt > 0` und `pv < min_pv_watt` → `einschalten=None`
     („Zeitfenster aktiv, aber PV zu wenig").
  4. Sensor fehlt → `einschalten=None`.
  5. `temp <= max_temp_fuer_einschalten_c` → `EIN`; sonst `AUS`.
- **Konfig:** `zeitfenster.{aktiv (false in JSON), prioritaet (53),
  start_uhr (16), ende_uhr (17), modus ("einschalten"),
  temperaturfuehler (mitte), max_temp_fuer_einschalten_c (44.5),
  min_pv_watt (410)}`.

---

### 5.14 Abweichung (Prio 47) – Sollwertregler mit Hysterese

- **Zweck:** Hält die Boiler-Temperatur (Fühler unten) nahe am Sollwert
  (`solltemperatur_c`). Es ist die **Basis-Regel**, wenn keine PV-/Batterie-/
  Prognose-Regel greift – mit Tiefschutz und Schichtungs-Logik.
- **Eingänge:** `temp_dict[temperaturfuehler]` (unten), `kompressor_ein`,
  `now_hour`, `feedin_watt`, `soc`, `bademodus_aktiv`.
- **Logik** (`evaluate_abweichung`), `abweichung = soll − ist`:
  1. Sensor fehlt → inaktiv.
  2. **AUS:** `abweichung <= ausschalten_bei_abweichung_k` (0.7) → `AUS`
     (Ziel erreicht/überschritten).
  3. Nachtsperre **und nicht** Bademodus → inaktiv (kein Einschalten).
  4. **EIN** wenn `abweichung >= einschalten_bei_abweichung_k` (4.9):
     - **Schichtungs-Warmstart (neu):** Fühler ≠ `oben` und
       `oben >= schichtung_min_oben_c` (42):
       - `schichtung_erlaube_start=true` (Standard: false) → `EIN` **mit dynamischer
         Obergrenze**: `state.control.schichtung_oben_max = oben + 1 K`
         (via `regel_dict`). Damit heizt die WP nach einer Legionellenfahrt
         (oben heiß, unten/mitte kalt) wieder – aber die obere Schicht darf
         nur noch um `schichtung_max_steig_k` (Standard **1,0 K**) steigen.
         `handle_compressor_on` lehnt einen Start ab, wenn `oben` bereits
         auf/ueber der Obergrenze steht (Befund 15.10.2026: sonst nur ein
         48-Sekunden-Lauf); `handle_compressor_off` stoppt den Lauf bei
         Erreichen der Obergrenze (`Schichtungs-Obergrenze`).
         **Ausnahme Legionellenfahrt/Nachlauf** (`_schichtungsdeckel_aktiv`,
         Befund 30.10.2026): Dort ist der Deckel außer Kraft, weil genau das
         Weiterheizen der oberen Schicht gewollt ist (Ziel 60 °C) und
         Boiler-Maximum/Überhitzungsschutz über dieselbe Anhebung auf
         `legionellen_max_temp_c` (65 °C) stehen. Zuvor beendete der Deckel
         eines alten Warmstarts die Prophylaxe bei `unten` 48,4 °C
         (`reason=schichtung`); die Basis `schichtung_oben_start` bleibt dabei
         erhalten.
         **Phasenende:** Fällt `oben` unter die Basis, ist die Warmstart-Phase
         vorbei – dann verfallen Deckel **und** Basis (`handle_compressor_on`).
         Solange `oben` die Basis hält, bleibt der Deckel stehen (die Phase
         erlaubt insgesamt `schichtung_max_steig_k`).
       - `schichtung_erlaube_start=false` → alte Logik: `einschalten=None`
         (kein Netz-Start, wenn oben noch warm – vermeidet unnötiges Heizen
         nach Zapfen).
     - **Quellen-Gate** (`quelle_warten=true`, Default):
       `temp > soll − netz_notfall_offset_k` (44 − 8 = 36) und keine PV/Batterie-
       Quelle → `einschalten=None` („wartet auf PV/Batterie (Netz erst unter
       36 °C)"). Erst unter der Tiefschutz-Grenze darf mit **Netzstrom** geheizt
       werden.
     - Sonst → `EIN`.
  5. In der Hysterese (zwischen `ausschalten_bei` und `einschalten_bei`) →
     `einschalten=None`.
- **Konfig:** `abweichung.{prioritaet (47), solltemperatur_c (44),
  temperaturfuehler (unten), einschalten_bei_abweichung_k (4.9),
  ausschalten_bei_abweichung_k (0.7), schichtung_min_oben_c (42),
  schichtung_erlaube_start (true), schichtung_max_steig_k (1.0)}`.
- **Besonderheit:** Der **Bademodus** hebt nicht nur den Sollwert (Kap. 2.2),
  sondern lässt die Abweichungs-Regel auch **während der Nachtsperre**
  einschalten.

---

## 6. Manuelle Overrides & Legacy

### 6.1 API-Befehle (`/control` in `api.py`)

| Befehl | Wirkung | Beispiele |
|---|---|---|
| `force_on` | Kompressor **nach den Sicherheitsprüfungen** einschalten; der API-Befehl wird vom Main-Loop serialisiert verarbeitet | `{"command": "force_on"}` |
| `force_off` | Kompressor **sofort** ausschalten; bei bereits AUS wird die OFF-Zeit nicht künstlich erneuert | `{"command": "force_off"}` |
| `set_mode` | Bedienmodus setzen/ändern | `{"command":"set_mode","params":{"mode":"bademodus","active":true}}` |

Erlaubte Modusnamen: `bademodus`, `urlaubsmodus` (`ALLOWED_MODES`). Andere Werte
werden mit `400 Bad Request` abgelehnt. Die API-Clients (Webapp z. B.) rufen
`toggleMode()` für die Schalter auf.

Schreib- und Exportbefehle benötigen `WPS_API_KEY`. Die API legt manuelle Befehle in eine begrenzte Queue; der Main-Loop verarbeitet sie nach Druck-, Sensor- und Sicherheitsprüfungen. So schreiben API und Regelung nicht gleichzeitig auf den GPIO.

### 6.2 Hardware-Steuerungstyp

- `wp.typ = "binaer_ein_aus"`: Die WP wird binär (Relais) ein-/ausgeschaltet –
  keine Modulierung. `hardware.py` steuert GPIO (Relais für Kompressor,
  Eingang für Druckschalter); `hardware_mock.py` ersetzt GPIO in Entwicklung.

### 6.3 Legacy / archivierte Modi

Die frühere modusbasierte Logik (`archive/legacy_control_logic.py`,
`archive/legacy_main.py`) ist **archiviert und wird nicht mehr importiert**.
Übrig gebliebene Helfer in `logic_utils.py` dienen nur noch der
Status-Anzeige/Abwärtskompatibilität:

- `is_solar_window(...)`: Prüft, ob man im „Solarfenster" nach der
  Nachtabsenkung ist (berechnet aus `NACHTABSENKUNG_END` + `SOLAR_WINDOW_HOURS`).
- `ist_uebergangsmodus_aktiv(...)`: Prüft die alten Übergangszeiten
  (`UEBERGANGSMODUS_MORGENS_ENDE` / `UEBERGANGSMODUS_ABENDS_START`).

Diese Legacymodi steuern **nichts mehr** – Entscheidungen trifft ausschließlich
die Prioritäten-Engine.

---

## 7. Kurzübersicht

### 7.1 Bedienmodi (Kap. 2)

| Modus | Aktivierung | Parameterverschiebung |
|---|---|---|
| Normalmodus | default | – |
| Bademodus 🛁 | Benutzer | Soll +3 K, Nachtsperre erlaubt, setzt Sommer-Offset aus |
| Urlaubsmodus 🌴 | Benutzer | Soll −15 K |
| Sommer-Modus ☀️ | automatisch (3 gute Tage) | Soll −3 K, PV-Ausschalt-/Einschaltpunkte −2 K |

### 7.2 Regeln & Prioritäten (Kap. 5)

| Prio | Regel | Kernwirkung |
|---|---|---|
| 110 | Notfallschutz | Reiner Schutzleiter: ≤36 °C heizt vor allen Sperren |
| 100 | Wochenende | blockiert vor 9 Uhr am Sa/So |
| 90 | Legionellen | 60 °C 1×/Woche (einmalig) + 10 min Halteprobe ≥ 55 °C, ohne Weiterheizen; Wochenend-Nachholung |
| 85 | Einspeisung | Heizen ab 7500 W Einspeisung |
| 82 | CalcStart | Startrechnung zur wirksamen Zielzeit (verlässliche Zapfzeit − `ziel_vorlauf_h`, sonst Rückfall; PV-Faktor, Mittagsstromtief) |
| 78 | AdaptivePV | Exklusive PV-Schwelle (300 W Basis), sobald Forecast da |
| 78 | PV_unten/PV_mitte | PV-Backup bei fehlendem Forecast (500/700 W) |
| 75 | Batterie | Heizen aus Batterie (SOC ≥ 90, kein Netzbezug) |
| 65 | MindestTemp-* | Fenster-Garantien (oben mittags ≥ 40, mitte abends ≥ 42) |
| 60 | Komfort | PV-Komfort ≤ 38 °C mit PV (AUS 42 °C); Notfall liegt bei Prio 110 |
| 57 | Forecast | Vorheizen bei schlechter, Sparen bei guter Prognose |
| 53 | Zeitfenster | Festes Fenster (aktuell inaktiv) |
| 47 | Abweichung | Soll 44 °C ± 4,9/0,7 K Hysterese |

### 7.3 Die wichtigsten Querverweise

- `REGELWERK.md` – Regelsicht auf die Gesamtlogik (inkl. Zielbild).
- `STEUERUNGSMODI.md` (diese Datei) – Modus- und Engine-Sicht.
- `wp_steuerung_parameter.json` – alle Regelparameter (JSON-Config).
- `config.ini.example` – INI-Basiskonfiguration (Urlaubsmodus, Sensoren, Solax).
- `tests/` – Unit-/Integrationstests der einzelnen Regeln.

---

## 8. Logging & Analyse

### 8.1 Log-Marker (fuer spaetere Analyse)
- **GitHub-Revision:** Jeder Neustart schreibt
  `Start WPSteuerung | GitHub-Rev: <kurz-hash> [branch] Betreff` – Logdateien
  sind damit eindeutig einer Code-Version zuordenbar. Zusaetzlich traegt seit
  dem 18.10.2026 **jede Zeile** des Entscheidungslogs (`entscheidungs_log*.jsonl`)
  und der Zyklus-CSV (`rev`-Spalte) den Code-Stand: beide Dateien werden
  monatlich rotiert und mischen sonst mehrere Code-Versionen, ohne dass
  erkennbar ist, welcher Fix schon lief. Format `0cc0760` (identisch mit dem
  Commit), `0cc0760+` (python-Dateien lokal geaendert) oder `unbekannt`
  (kein Repo/git). Quelle: `code_revision.py`.
- **Kompakt-Log:** Die 15-Zeilen-Regelbewertung erscheint nur bei
  Verdikt-Wechsel oder als 60-Min-Snapshot.
- **Status-Kontext:** `PV=…W | Einspeis=…W | SOC=…% | Alter=…s`; veraltete
  Solax-Daten werden mit `| STALE` gekennzeichnet (ab
  `SOLAR_DATA_STALE_THRESHOLD_MIN`, dort pausieren die PV-Regeln). Seit dem
  Befund 18.10.2026 gibt es eine Vorwarnstufe: ab `SOLAR_DATA_ALTER_WARNUNG_MIN`
  (5 min) steht `| Daten altern` im Status - die Regelung arbeitet dann bereits
  mit alten Werten, pausiert aber noch nicht (Log: `Alter=427s` ohne Hinweis).
- **Event-Codes:** `Kompressor EIN (cycle=7)`, `… AUS (cycle=7) reason=…`
  (`regel_aus | boiler_max | overshoot_vorhersage | start_vorhersage |
  schichtung | mindestlaufzeit`).
- **Sensor-Degradation:** Steigende w1-Lesefehler-Rate warnt auf
  Zweierpotenz-Schwellen (1, 2, 4, 8, …).

### 8.2 Analyse-Skript (`Analyse/log_analyse.py`)
Erzeugt aus dem Upload-Log einen Report + CSVs unter `logs/analyse_*/`:
`analyse_bericht.md`, `zyklen.csv`, `entscheidungen_kontext.csv`,
`morgen_netzbezug.csv`, `ereignisse.csv`, `tagesuebersicht.csv`.

### 8.3 wp-manager (Optionen)
- **12/13** Logs nach Zeit/Dauer, **14** Upload `heizungssteuerung.log` (Catbox),
- **15** Entscheidungs-Log anzeigen (inkl. KPIs), **16** Upload `entscheidungs_log.jsonl`,
- **17** Zyklen-Analyse anzeigen, **18** Upload `zyklen.csv`.
