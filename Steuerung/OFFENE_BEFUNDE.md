# Befunde, Warnungen und offene Punkte

Stand: 24.10.2026 (Branch `entwicklung`, Basis-Commit `2019248`
„unfertige api und zapfraten fix"; Nacharbeit in `fd72bc9` und im
Folge-Commit zu W1/B5).

Diese Liste sammelt die gemeldeten Fehler/Schwachstellen, den jeweiligen
Bearbeitungsstand und die Analyse der beiden Log-Warnungen
(`/status` langsam, Start-Antizipation). Sie ist die Arbeitsliste für die
nächsten Schritte – **nicht** eine Beschreibung des Soll-Zustands.

## 1. Befundliste

| Nr. | Schwere | Komponente | Befund | Status |
|-----|---------|------------|--------|--------|
| B1 | hoch | `main.py`, Legionellen-Planung | Die 7-Tage-Schleife (`range(0, 8)`) plante auch Tage der **nächsten Kalenderwoche**. War der nächste Freitag besser als das aktuelle Wochenende, wurde die Fahrt still um eine Woche verschoben; am Montag schlug dann der Hygiene-Notfall an. | **erledigt** (`2019248`, Test `test_naechste_kalenderwoche_wird_nicht_geplant`) |
| B2 | mittel | `priority_control_logic.py`, Zapf-Vorhaltung | `planned_date` (Legionellen-Termin) überschrieb den Wochentag der gelernten Zapfmenge. Stand der Plan z. B. auf Sonntag, rechnete CalcStart die ganze Woche mit dem Sonntagsverbrauch (Baden) statt mit dem Werktagswert (Duschen). | **erledigt** (`2019248` + Test; Code/Kommentar hier auf „immer heute" bereinigt) |
| B3 | mittel | `api.py`, `/status` | Entscheidungs-Historie und KPIs wurden bei jedem 5-s-Poll neu von der SD-Karte gelesen (2–4 s auf dem Pi) → `/status` über der 3-s-Warnschwelle, WebApp-Timeout. Der erste Cache-Ansatz (10 s, Berechnung im Request) ließ bei 5-s-Poll noch jeden zweiten Request rechnen. | **erledigt** (hier fertiggestellt: 30 s TTL, stale-while-revalidate, Single-Flight-Hintergrund-Refresh, Tests) |
| B4 | – | `richtige_config.ini` | **Kein Bug:** lokale Altversion der Config mit echten Zugangsdaten/Keys. Sie ist per `.gitignore` ausgeschlossen und wird bewusst **nicht** auf GitHub veröffentlicht; maßgeblich ist die Config auf dem RPi (nicht identisch mit dieser Altdatei). | **kein Handlungsbedarf** – `git ls-files` bestätigt: nicht versioniert (nur `Steuerung/config.ini.example`); `test_telegram_handler.py` liest sie fehlertolerant |
| B5 | niedrig | `weather_forecast.py` | Docstring behauptete „IMMER genau 8 Werte", geliefert werden seit dem 7-Tage-Upgrade 9 (`forecast_tage`). | **erledigt** – Docstring nennt jetzt 9 Werte inkl. `forecast_tage`; die Tests nageln `len(result) == 9` an allen Erfolgs- und Fehlerpfaden fest |
| B6 | mittel | `webapp/index.html`, `service-worker.js` | WebApp-Timeout `STATUS_TIMEOUT_MS` war 8 s und lag damit unter der realen `/status`-Dauer auf dem Pi. | **erledigt** (`2019248`: 12 s; hier Version `1.10.27` + Shell-Cache `v7`, damit die neue Hülle geladen wird) |
| B7 | niedrig | Repo-Hygiene | Der unfertige Commit enthielt 28 Backup-CSVs (`backup/`), `csv log/heizungsdaten.csv`, `Updater/wp-manager.sh.bak`, `Steuerung/test_config.ini` und das Wegwerf-Skript `test_header_fix.py` (nur `print`, keine Assertions, legte `backup/` im Root an). | **erledigt** (entfernt, `.gitignore` ergänzt, echter Test `tests/test_csv_header_fix.py`) |
| B8 | mittel | `safety_logic.py`, `main.py` (Alarmweg) | **Failsafe-Audit 12/2026:** Der Verdampfer-Schutz (`check_verdampfer_schutz`) war der einzige Schutzpfad ohne Meldung auf WARNING-Ebene. Sensorfehler (ERROR) und Übertemperatur (CRITICAL) erreichen den Betreiber über den TelegramHandler (ab WARNING am Root). Der Verdampfer-Block setzte nur `blocking_reason` und schwieg – und der dedizierte Alarmweg (`check_and_send_alerts`, Schritt 6) läuft nur im True-Zweig von `check_safety_limits`, wurde im False-Zweig also nie erreicht. Ein vereister Verdampfer, der jeden Start verhindert, blieb dadurch unsichtbar. | **erledigt** – gedrosselte WARNING im Verdampfer-Schutz (ungueltig + zu kalt), Regressionstest `test_verdampfer_block_gibt_eine_warnung_aus` |

### Failsafe-Audit (12/2026) – geprüft und in Ordnung

Der Audit hat die gesamte Schutz- und Sichtbarkeitskette geprüft. Folgende
Punkte sind **korrekt verdrahtet** und blieben unverändert (hier festgehalten,
damit niemand sie beim Refactoring „vereinfacht“):

* **Einziger Sicherheits-Einstieg:** `pcl.check_safety_limits` bündelt
  Sensorprüfung, Überhitzung (oben **und** unten) und Verdampfer-Schutz.
  `test_safety_verdrahtung.py` nagelt die Verdrahtung fest (der historische
  Bug vom 02.09.2026 – Funktion vorhanden, Aufruf gelöscht – ist genau
  deshalb entstanden und genau deshalb jetzt getestet).
* **Sensor-Degradation:** DS18B20-Lesung mit CRC-Check, Range-Check und
  Median-of-3-Glitchfilter (`sensors.py`); Fehlerzähler mit logarithmischen
  Warnungen; unplausible Werte werden in der Regel-Engine als DEFEKT
  verworfen (`regel_helpers._parse_sensor`, −30…99 °C, Warn-Drossel 10 min).
* **Fail-safe bei Phasenfehlern:** Daten- und Regelphase schalten bei Fehler
  ab (`force=True`) und zählen `consecutive_control_errors`
  (`main_phases.py`); optionale Phasen (VPN/Forecast/API-Health/Logging)
  dürfen die Regelung nie blockieren.
* **Not-Aus ist persistent und restart-fest:** Sperrdatei mit fsync,
  Exitcode 42 gekoppelt an `RestartPreventExitStatus=42` in der Unit
  (Contract-Test `test_notaus.py`); die Sperre wird **nur** explizit
  aufgehoben (Telegram/API/Hand), nie durch Neustart/Crash.
* **Startfehler vor dem Logging:** `startfehler_meldung.py` (nur
  Standardbibliothek, wirft nie) schreibt Traceback in
  `letzter_startfehler.txt`, meldet an Healthchecks + Telegram, gedrosselt
  30 min je Signatur – Anzeige im Manager-Header (Option 27).
* **Neustart-Schleifen-Dämpfung:** `start_daempfung.py` wartet ab dem 3.
  Fehlstart in 10 min in-process (5 min), statt systemd neustarten zu
  lassen; nur Startfehler werden gezählt, Laufzeit-Crashs starten sofort neu.
* **Sichtbarkeit geschützter Zustände:** Not-Aus und Schutzgründe stehen in
  der Statuszeile (`| NOT-AUS: …`, `| Blocking: …`) und über
  `blocking_codes` klassifiziert in der WebApp; INFO-Sperren (Boiler warm,
  Taktschutz) bleiben bewusst telegram-still.

*Offen aus dem Audit (keine Fixes, nur Vermerke für die Live-Prüfung):*
ein einzelner defekter Boiler-Fühler stoppt die Heizung weiterhin komplett
(konservativ, schützt vor Überhitzung; Redundanz über „erster gültiger
Fühler“ existiert nur im Notfallschutz, nicht in der Safety-Sperre) – bei
gehäuften Sensorfehlern im Manager-Header (Option 3/16) prüfen, ob ein
Fühler ersetzt werden muss.

**Nachtrag 12/2026 (Sensor-Notbetrieb umgesetzt):** Der Vermerk oben ist
abgearbeitet. Genau ein defekter Boiler-Fühler aktiviert jetzt den
**Sensor-Notbetrieb** (`notbetrieb.py`): nur der Notfallschutz heizt,
Überhitzungs-Schwelle auf 50 °C gekappt, Lernen pausiert, Manual-Force
gesperrt. Telegram meldet Eintritt (sofort), Tages-Erinnerung und
Entwarnung; die Drossel verhindert Flut. Bei ≥2 defekten Fühlern bleibt
es beim Totalaus, der Verdampfer-Schutz bleibt unverändert hart.
Regressionstests: `tests/test_sensor_notbetrieb.py` (Verdrahtungsebene)
plus angepasste Safety-Tests in `test_safety_verdrahtung.py`. Beim Audit
ebenfalls gefunden und behoben: fehlende `None`-Guards für `t_oben` in
Schritt 4 von `check_safety_limits` (Crash bei defektem oberen Fühler).

### Was am unfertigen Commit konkret nachgearbeitet wurde

* **B3 (`api.py`)** – Der Cache rechnet nicht mehr im Request:
  * `_ENTSCHEIDUNGEN_KPI_TTL_SEC = 30 s` (statt 10 s). Bei 5-s-Poll rechnet
    der Pi höchstens alle 30 s statt jeden zweiten Request.
  * `_hole_entscheidungen_und_kpis(..., rechne_auswertung=...)`:
    Request → nur Cache lesen, bei Ablauf `_starte_entscheidungen_refresh()`
    (Hintergrund, Single-Flight) und den letzten gültigen Stand liefern.
    Vorwärmen (`erwaerme_auswertungen`, Startpfad) → synchron rechnen.
  * `time.monotonic()` + `None` als „nie berechnet" (NTP-Sprünge können den
    Cache nicht dauerhaft frisch halten).
  * Tests: Cache-Treffer, „Request rechnet nie selbst", Single-Flight;
    `conftest.py` setzt den Cache vor jedem Test kalt (sonst wandern
    Mock-Werte zwischen Tests).
* **B2 (`priority_control_logic.py`)** – Der Sonderfall ist entfernt:
  `_zapf_wochentag = now_local.weekday()`; der Kommentar erklärt, warum der
  Legionellen-Plan hier **nicht** mehr hineinwirkt.
* **B7** – Die Backup-CSVs stammten aus `utils.backup_csv()`, das relativ
  zum Arbeitsverzeichnis `backup/` anlegt. Der neue pytest-Test läuft in
  `tmp_path`, prüft die Reparatur **mit Assertions** und dass das Backup
  außerhalb des Projektordners landet.

## 2. Warum kamen die Warnungen im Log?

### W1 – `/status brauchte 3.7 s` und `WebApp-Fehler: Statusabruf Zeitüberschreitung`

```
WARNING - /status brauchte 3.7 s (Warnschwelle 3 s) - die WebApp bricht nach 8 s ab
WARNING - WebApp-Fehler (Seite /, Version 1.10.26): webapp: Statusabruf: Statusabruf Zeitueberschreitung
```

**Ursache (Kette):**

1. Die WebApp pollt `/status` alle **5 s**.
2. In `/status` wurden (bis 24.10.2026) bei **jedem** Aufruf
   `entscheidungs_log.historie()` **und** `entscheidungs_log.kpis()`
   aufgerufen. Beide lesen und parsen `Steuerung/entscheidungs_log.jsonl`
   von der SD-Karte: auf dem Pi 2–4 s.
3. Parallel laufen Sensorabfragen (1-Wire, ~750 ms je Fühler) und
   Netzarbeiten. Der 10-s-Regelzyklus und der `/status`-Poll überholen
   sich; die Antwortzeiten summieren sich.
4. Über Tailscale/WLAN kommt Netzlatenz dazu. Überschreitet die Antwort
   3 s → Warnung; reißt sie 8 s → bricht die WebApp ab
   (`STATUS_TIMEOUT_MS`) und zeigt „keine Werte".

**Das war kein Regelungsfehler** – Temperaturen und Kompressor-Status
standen längst bereit. Es war reine I/O-Last.

**Maßnahmen (Stand jetzt):**

* B3: Historie/KPIs sind 30 s gecacht und werden **nie im Request**
  gerechnet (stale-while-revalidate, Single-Flight). Antwortzeit < 1 ms.
* B6: WebApp-Timeout 8 s → 12 s puffert Verbindungsspitzen.
* Bereits vorher umgesetzt (23.10.2026): PV-Profil/14-Tage-Auswertung laufen
  nur im Hintergrund, `/status` liest nur Caches; Single-Flight verhindert
  paralleles Rechnen mehrerer Polls.
* Der `_melde_langsame_antwort`-Wächter bleibt aktiv (Warnschwelle 3 s,
  gedrosselt auf 5 min). Er ist das Frühwarnsystem, falls wieder etwas
  Teures in den Request-Pfad gerät.

**Nachgezogen (07.11.2026): jede WebApp-Fehlermeldung steht im Log.**
Bisher meldeten nur der Statusabruf und unbehandelte JS-/Promise-Fehler an
`/debug/clientfehler`; Fehler aus `/errors`, `/health`, `/analysis/quality`,
`/history`, `/control`, fehlende DOM-Elemente (`setText`/`#app`) und die
Service-Worker-Registrierung blieben in der Browser-Konsole bzw. auf der
Karte stehen. Jetzt geht jeder dieser Pfade ins Steuerungs-Log; das
`typ`-Feld (`status`, `historie`, `health`, `analyse`, `errors`, `befehl`,
`ui`, `sw`) ordnet die Zeile ein. Gedrosselt wird zweistufig: im Client
60 s je Text (sonst 12 POSTs/Minute beim 5-s-Poll), im Server 5 min je
Meldung. Die Meldungen tragen `kein_telegram` – ohne diese Markierung
würde ein Handy im Funkloch im Poll-Takt Telegram-Nachrichten erzeugen.
WebApp-Version 1.10.29, Shell-Cache v9. Vertragstests:
`tests/test_webapp_fehlerleiste.py`, `test_clientfehler_geht_nicht_an_telegram`,
`test_telegram_ueberspringt_reine_diagnose_meldungen`.

**Umgesetzt (W1, 24.10.2026):** Das Status-Polling plant bei verstecktem Tab
oder offline sofort auf `HIDDEN_POLL_INTERVAL_MS = 30 s` um. Vorher lief der
5-s-Timer weiter, obwohl gar kein Request gemacht wurde (Timer-Wakeups,
Akku). Beim Sichtbarwerden aktualisiert `visibilitychange` sofort und stellt
den 5-s-Takt wieder her. Vertragstest:
`test_polling_wird_im_hintergrund_gedrosselt`.

**Weiter beobachten:** Timeout 12 s gegen die real gemessene
`/status`-Dauer im Log prüfen (Ziel < 500 ms nach dem Cache-Fix).

### W2 – `Info: Start-Antizipation: hub zur Obergrenze nur 5.5K (...)`

Kein Fehler, sondern ein **Schutzmechanismus**:

* Situation im Log: `unten 36.5 °C`, Ziel `42.0 °C` → Hub 5,5 K.
  Gleichzeitig `Einspeis=-1455 W` (Netzbezug) und `SOC=15 %` → der Lauf
  wäre reiner Netzstrom.
* Bei Netzbetrieb gilt die **Mindestlaufzeit 60 min** (+ 1 min Reserve).
  Bei der gelernten Rate (6 K/h, Confidence 40 %) wäre das Ziel schon nach
  ~55 min erreicht.
* Die WP müsste also 5–6 min über das Soll heizen – und würde dabei die
  obere Schicht (`oben 56,9 °C`, `mittig 55,6 °C`) an Schichtungs- bzw.
  Überhitzungsgrenze treiben und dort abgeschaltet.
* Die Start-Antizipation verhindert genau diesen Zyklus: Sie wartet, bis
  der Hub für die volle Mindestlaufzeit reicht (Boiler ~1 K kühler) oder
  der Spätstart erreicht ist.

**Was dagegen tun?** Nichts erzwingen. Wenn der Zustand häufig auftritt,
sind die Stellschrauben: Mindestlaufzeit (Zyklus-Config), Zieltemperatur
von CalcStart oder die Schichtungsgrenze – nicht die Antizipation selbst.

## 3. Backlog (Reihenfolge = Vorschlag)

1. **B3 (Beobachtung, 11/2026 geprueft):** `/status`-Dauer im Log pruefen.
   Auswertung der lokalen Logs (10/2026–11/2026): **0 „… brauchte X s"-Warnungen**
   – `/status` bleibt also unter der 3-s-Warnschwelle. Die exakte Dauer ist
   jetzt präzise über die P95-Kennzahl sichtbar (`/health` bzw. `/metrics`,
   Feld `status_antwortzeit` / `wps_status_antwortzeit_p95_ms`). Ein TTL-Bump
   auf 60 s ist damit **nicht** nötig. (Nach dem nächsten Deploy P95 im
   Dashboard/Metrik kurz gegen 500 ms prüfen.)

   *Nachtrag 12/2026 (nach Deploy der Lern-/Regelungsänderungen
   `9ebd5ab`/`38aff58`/`ac476d2`/`fb4b5da`/`9ecbd44`):* Nach dem Deploy
   P95 im Dashboard (Header-Badge `#header-antwortzeit`, grün < Warnschwelle
   < Timeout) bzw. unter `/health` (`status_antwortzeit`) und `/metrics`
   (`wps_status_antwortzeit_p95_ms`) gegen das Ziel **< 500 ms** prüfen.
   Bleibt die P95 über mehrere Stunden im unteren-ms-Bereich (< Warnschwelle
   3 s) und ohne neue „… brauchte X s“-Warnungen im Log, ist B3 als
   **erledigt** zu schließen; andernfalls TTL/Cache erneut bewerten.

   *Ergebnis 09.12.2026 (Deploy `826279e` live geprüft):* `/health`
   meldet `status":"ok"`, `version":"826279e"`, SD/CSV ok,
   `consecutive_control_errors":0`. Die `/status`-P95 liegt bei
   **~45–56 ms** (19 Messungen, max 56,1 ms, letzte ~3–47 ms) – weit unter
   dem 500-ms-Ziel und der 3-s-Warnschwelle; `/metrics`
   (`wps_status_antwortzeit_p95_ms`) bestätigt denselben Wert. **B3 ist
   damit erledigt** (kein TTL-Bump nötig; bei erneutem Auftreten der
   Kennzahl über Stunden beobachten).

   *Nebenbefund 09.12.2026 (beim Deploy-Check gefunden, behoben):*
   Die Stunden-Korrekturfaktoren 9–17 Uhr klemmten auf 0,2, weil die
   Stundenprognose doppelt mit der Arrayfläche multipliziert wurde:
   `priority_control_logic` rechnet W/m² × Fläche → Watt,
   `_erfasse_stunden_abweichung` multiplizierte erneut mit der Fläche
   (Live: Stunde 14 mit 159 W/m² als 16.048 Wh gebucht statt ~1.605 Wh).
   Fix: Die Lernengine integriert die bereits in Watt vorliegenden
   Werte direkt (Watt × Zeitanteil); die betroffenen Tests bilden jetzt
   die Produktiv-Semantik (Watt) statt W/m² ab. Alt-Einträge der letzten
   14 Tage bleiben bis zur Neulernung verfälscht, werden aber durch
   Median + Klemmung 0,2–2,0 begrenzt und ab dem Folgetag ersetzt.
2. **erledigt (11/2026):** `/status`-Antwortzeit als eigene Kennzahl in der
   Diagnose. `_erfasse_antwortzeit` schreibt jede echte `/status`-Dauer in
   einen bounded Ringspeicher (60 Werte, ~5 min bei 5-s-Poll);
   `_status_antwortzeit_kennzahl()` liefert P95/Max/Min/letzte plus Schwellen
   (`warnschwelle_ms`, `timeout_ms`). `/health` enthaelt das Feld
   `status_antwortzeit` - "langsam" ist damit vor dem Timeout sichtbar.
   Vorwaerm-Werte werden ausgelassen (verzerren die P95 nicht). Tests:
   `tests/test_status_antwortzeit.py`. Die WebApp zeigt die P95 seit 1.10.45
   als Header-Badge (`#header-antwortzeit`, gruen < Warnschwelle < Timeout).
3. **erledigt (11/2026):** WebApp-Poll nach sehr langer Inaktivität aussetzen.
   `webapp/index.html` merkt sich mit `hiddenSince`, seit wann der Tab
   versteckt ist; nach `HIDDEN_STOP_AFTER_MS` (1 h) setzt `startStatusPolling`
   die Schleife ganz aus (keine Timer-Wakeups). `visibilitychange` startet sie
   beim Sichtbarwerden sofort neu. Version 1.10.44, Service-Worker-Cache v25.
