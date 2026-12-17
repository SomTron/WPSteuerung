# Regelwerk der WP-Steuerung

Diese Datei beschreibt die komplette Entscheidungslogik der Warmwasser-Wärmepumpe.
Die Steuerung ist eine **prioritätenbasierte Regel-Engine**: Jeder Zyklus bewertet
alle Regeln (`bewerte_alle_regeln` in `priority_control.py`), und die Regel mit der
**höchsten Priorität, die eine klare Entscheidung (EIN/AUS) liefert, gewinnt**.

---

## 1. Betriebsweise (Zielbild)

| Ziel | Umsetzung |
|---|---|
| **Nie wärmer als 48 °C (normal) / 65 °C (Legionellen)** | `sicherheit.max_temp_c = 48` im Normalbetrieb; während Legionellenprophylaxe temporär auf `legionellen_max_temp_c = 65` angehoben |
| **Nachts so wenig wie möglich laufen** | Nachtsperre 19–8 Uhr: keine Einschaltungen außer expliziten Garantien |
| **Strom-Priorität: PV direkt > Batterie > Netz** | PV-Regeln + AdaptivePV reagieren auf echte Netzeinspeisung; Batterie-Regel nutzt nur SOC-Überschuss ohne Netzkauf; Netzstrom nur für die expliziten CalcStart-Komfortgarantien nach etappenweiser Freigabestunde |
| **Boiler als PV-Buffer** | Bei Überschuss heizen bis 48 °C; bei schlechter Prognose morgen → heute vorheizen; bei guter Prognose → heute sparen |
| **Dauer-Sonne → Buffer nicht voll laden** | Sommermodus senkt nach 3 guten Tagen den Abweichungs-Soll (−3 K) und die PV-Abschaltpunkte (−2 K → 46 °C statt 48 °C) |
| **Komfort-Garantien** | **Abend/Mittag über CalcStart (P82):** CalcStart-Mittag (Fühler Mitte, Netz ab 10:00) und CalcStart-Abend (Fühler unten, Netz ab 16:00) heizen bei Bedarf **auch aus dem Netz** und sind von der Start-Antizipation ausgenommen. Für beide Etappen gilt symmetrisch bei verlässlicher Lernung: wirksame Zielzeit = gelernte Zapfzeit − `ziel_vorlauf_h` (Standard 1 h); ohne verlässliche Lernung bleibt die konfigurierte Etappen-Zielzeit (`12:00` bzw. `18:00`) der Rückfall. Die frühere MinTemp-Abend-Mitte-Garantie (P65) ist entfallen. |

---

## 2. Prioritäten-Übersicht

| Prio | Regel | Zweck | Quelle |
|---|---|---|---|
| 110 | **Notfallschutz** | Reiner Schutzleiter: ≤36 °C heizt vor allen Sperren (Wochenende, Nachtsperre); Abschaltung nur am *eigenen* Lauf; **spätestens bis `bis_uhr` (22:00)**, nachts gesperrt; Start nur, wenn die Mindestlaufzeit vorher endet (Ausnahme Legionella) | `notfallschutz` |
| 100 | Wochenende | Wochenend-Vorheizen ab `fruehestens_uhr` (9 Uhr). **Blockt auch den Legionellen-Start** vor 9 Uhr – die Fahrt wird ab 9 Uhr nachgeholt (`test_legionellen_mode.py`) | `wochenende` |
| 90 | Legionellen | Legionellenprophylaxe 1×/Woche (Ziel 60 °C, Limit 65 °C); **temporär hebt Boiler-Limit von 48 auf 65 °C** | `legionellen` |
| 85 | **Einspeisung** | PV-Shaping am Netzlimit (7500 W) – gratis Strom nutzen | `einspeisung` |
| 82 | CalcStart | Berechneter Start je Etappe (Mittag/Abend: verlässliche Zapfzeit − `ziel_vorlauf_h`, sonst Rückfall 12:00 bzw. 18:00) | `calculated_start` |
| 78 | **AdaptivePV** | Exklusive PV-Schwelle, sobald Forecast vorhanden | `adaptive_pv` |
| 78 | PV_unten / PV_mitte | PV-Backup bei fehlendem Forecast (500/700 W). **Derzeit praktisch ruhend**: seit AdaptivePV (Sep. 2026) greift es nur noch, wenn keine Prognose vorliegt | `pv_regeln[]` |
| 75 | **Batterie** | Heizen aus voller Hausbatterie ohne Netzbezug. **Derzeit `aktiv=false`** – den Batterie-Pfad deckt das Quellen-Gate der Abweichungs-Regel ab (SOC ≥ 90 % ohne Netzkauf) | `batterie` |
| 65 | **MinTemp-\*** | Mindest-Temperatur-Garantien pro Fühler+Zeitfenster. **Derzeit ohne Einträge** – die Komfortgarantie läuft über CalcStart (P82) | `mindest_temp` |
| 60 | Komfort | PV-Komfort ≤ 38 °C mit etwas PV (nur PV); Notfall liegt bei Prio 110. **Derzeit `aktiv=false`** – den Komfort-Boden deckt CalcStart (42 °C) | `komfort` |
| 57 | Forecast | Morgen schlecht → heute vorheizen; morgen gut → sparen | `forecast` |
| 53 | Zeitfenster | Zeitfenster 16–17 Uhr mit min. 410 W PV. **Derzeit `aktiv=false`** (von AdaptivePV abgelöst) | `zeitfenster` |
| 47 | Abweichung | Solltemperatur ± Hysterese am unteren Fühler | `abweichung` |

Dazu immer aktiv (keine Priorität nötig):

- **Nachtsperre** (19–8): blockt alle *Einschaltungen*; Ausnahmen siehe unten
- **Sicherheit**: Überhitzung/Notfall greift vor allem anderen

> **Wer liefert das 48-°C-AUS?** `AdaptivePV`, `CalcStart` und `Einspeisung`
> haben alle einen eigenen AUS-Zweig bei `tmax_c` (48 °C). Im Entscheidungslog
> steht dort fast immer `Einspeisung`, weil sie die höchste dieser Prioritäten
> hat (85). Nachts (Nachtsperre) sind alle drei inaktiv – dann übernimmt
> `Abweichung` (Prio 47) das AUS, weil `soll − temp` dort ≤ +0,0 K ist.
> Der Boiler-Deckel wird also immer von genau einer Regel getragen; die
> AUS-Zweige der niedriger priorisierten Regeln sind der Rückfall.

---

## 3. Die Regeln im Detail

### 3.1 Einspeisung (PV-Shaping am Netzlimit) — Prio 85

> Vorgabe: Es darf nicht mehr als ~7500 W eingespeist werden. Genau dieser
> Zeitraum ist der ideale Heizzeitraum – der Strom wäre sonst gedrosselt worden.

- **EIN**, sobald `feedinpower ≥ einspeisegrenze_watt` (7500 W) und der Regelfühler
  unter `ausschalten_bei_c` (48 °C) liegt
- **Weiterlauf**, solange `feedinpower ≥ weiterlauf_ab_watt` (6500 W): Die WP zieht
  selbst ~600 W, die Einspeisung bricht beim Start also um diesen Betrag ein – der
  Abschlag verhindert Flattern
- **AUS** bei Fühler ≥ 48 °C
- Respektiert die Nachtsperre (nachts gibt es keine PV-Einspeisung)

Konfiguration: `einspeisung.{einspeisegrenze_watt, weiterlauf_ab_watt,
ausschalten_bei_c, temperaturfuehler}`

### 3.2 CalcStart — Prio 82

Berechnet selbstständig, wann der Kompressor spätestens starten muss, damit zur
Abend-Zapfzeit genug warmes Wasser bereitsteht. Die gelernte Zapfzeit ist
der erwartete Zapfzeitpunkt; damit der Speicher schon vorher warm ist,
gilt als wirksame Zielzeit **Zapfzeit − `ziel_vorlauf_h`** (Standard 1 h):

- Ziel: `solltemperatur_c` (42 °C) am unteren Fühler zur wirksamen Zielzeit.
  Bei verlässlicher Abend-Lernung: gelernte Zapfzeit − `ziel_vorlauf_h`.
  Ohne verlässliche Lernung bleibt die konfigurierte Etappen-Zielzeit
  `Abend.ziel_uhr` (Live: 18:00) unverändert der Rückfall (siehe Kapitel 5).
- `target_uhr` (Live: 18) ist nur der globale Rückfall ohne Etappe/Override;
  `ziel_vorlauf_h` wird **nicht** auf den Rückfall angewendet.
- Benötigte Vorlaufzeit = Temperaturdifferenz ÷ saisonal **gelernter Heizrate**
  (+ Sicherheitspuffer); bei sehr sonnigem HEUTE (`forecast_today_wh_qm`) wird der
  Puffer verdoppelt – dann wartet die Regel lieber auf kostenlosen PV-Strom
- Saisonaler Puffer schützt vor Kaltwasserschauern im Winter
- Konfigurierbarer Konflikt mit der Nachtsperre wird erkannt und geloggt

**Energie-Quellen-Gate mit errechnetem Spätest-Start:** Die Regel war quellenblind
und startete bei Bewölkung notfalls schon Stunden vorher mit Netzstrom. Jetzt:

- **Frühstart nur mit Quelle**: der knappe effektive Puffer (< 0,5 h) löst nur
  aus, wenn echte PV-Einspeisung (≥ `pv_einspeisung_min_watt`, 50 W) oder volle
  Batterie ohne Netzkauf (SOC ≥ `soc_min_prozent`) vorliegt
- **Ohne Quelle wartet die Regel** bis zum ERRECHNETEN Spätest-Start:
  `Zielzeit − berechnete Heizzeit − spaetstart_puffer_h` (0,5 h). Ab dort hat
  die Zapf-Garantie Vorrang – geheizt wird notfalls auch mit Netz, aber nur im
  letzten halben Stunde statt stundenlang vorher
- Der „ZU SPÄT"-Notfall (Puffer negativ) bleibt unverändert als letzte Rettung
- **Netz-Fallback etappenweise:** `calculated_start.etappen[].netz_fallback_ab_uhr`
  (Deployment: Mittag ab 10:00, Abend ab 16:00). Der globale Wert 12 gilt nur,
  wenn eine Etappe keinen eigenen Wert trägt – es gibt also keinen Netzstart
  mehr ab 0:00.
- **Sensor-Fallback:** `unten` ist zwingend; `mittig` und `oben` sind optional.
  Fehlen sie, entfällt nur die Vorwärtssimulation des Speichers; die Regel
  rechnet mit den verbleibenden Fühlern und gelernten Heizraten weiter.
- **Solar-Stale:** CalcStart bleibt auch bei veralteten Solax-Daten aktiv, weil
  es die Komfortgarantie trägt. Nur die PV-Quelle wird im Quellen-Gate verworfen.

### 3.3 PV-Regeln — Prio 78

Klassisches PV-Shaping über die **echte Netzeinspeisung** (`feedinpower`):
Solange Hausverbrauch und Batterieladung den Solarstrom schlucken, feuern sie
nicht – genau die gewünschte Reihenfolge PV-Haus → PV-Batterie → PV-WP.

- EIN bei Einspeisung ≥ Schwelle (500/700 W) und Fühler kalt (≤ 42 °C)
- Weiterlauf bis 48 °C, solange weiterlaufen_ab_pv_watt (50 W) erreicht bleibt
- Im **Sommermodus** werden ihre Abschaltpunkte abgesenkt (siehe 4.2)

### 3.4 Batterie-Regel — Prio 75

> Vorgabe: erst PV direkt, dann Batterie, erst ganz zum Schluss Netzstrom.

**Derzeit `aktiv=false`.** Den Batterie-Pfad deckt das Quellen-Gate der
Abweichungs-Regel ab (SOC ≥ 90 % ohne Netzkauf) – die Vorgabe bleibt damit
erfüllt; die Regel bleibt als eigenständiger Weg verfügbar.

Heizen mit Hausbatterie-Strom, **ohne dass das Haus Netzstrom kauft**:

- **EIN** wenn alle drei Bedingungen erfüllt sind:
  1. `soc ≥ min_soc_prozent` (90 %) – Batterie deutlich gefüllt
  2. `feedinpower ≥ max_netzbezug_watt` (−50 W) – kein nennenswerter Netzbezug
     (kleiner Negativ-Puffer toleriert Messrauschen)
  3. Fühler ≤ `einschalten_bei_c` (41 °C)
- **Weiterlauf** aus der Batterie bis zum Basisziel `ausschalten_bei_c` (42 °C),
  solange 1.+2. halten. Batterie ist bewusst **kein Solarbuffer**; der 48-°C-Puffer
  bleibt aktueller PV vorbehalten.
- Sinkt der SOC darunter oder bezieht das Haus Netz → keine Aktion (Schonung)
- **SOC-Hysterese** (`soc_hysterese_prozent`, default 2): Solange der Kompressor
  läuft, genügt für den Weiterlauf `min_soc − Hysterese` (z. B. 88 %). Ein
  1-%-Ticken der BMS-Anzeige an der Grenzkante bricht einen Lauf nicht mehr ab;
  ein *Neustart* erfordert weiterhin die volle Schwelle.
- Respektiert die Nachtsperre (nachts so wenig wie möglich)

Konfiguration: `batterie.{min_soc_prozent, max_netzbezug_watt, einschalten_bei_c,
ausschalten_bei_c, temperaturfuehler}`

### 3.5 Mindest-Temperatur-Garantien (MinTemp-*) — Prio 65

> Vorgabe: Ohne aktuelle PV-Quelle bleiben obere und mittlere Temperatur bei
> **42 °C**. Mit PV dürfen die PV-Regeln den laufenden Boiler bis maximal
> **48 °C** als Solarbuffer weiterführen. Nach dem Duschen wird nachts nicht
> mehr geheizt.

Pro Eintrag (`mindest_temp.eintraege[]`) gilt:

| Eintrag | Fühler | Garantie | Fenster (default) |
|---|---|---|---|
| Mittag-Mitte | mittig | ≥ 42 °C ohne PV / bis 48 °C mit PV | 9–16 Uhr |
| Abend-Mitte | mittig | ≥ 42 °C ohne PV / bis 48 °C mit PV | 17–22 Uhr *(lernend, effektiv bis Nachtsperren-Beginn)* |

- **EIN**, wenn der Fühler unter der Mindesttemperatur liegt – **auch während der
  Nachtsperre**, solange `"nachtsperre_ueberschreiben": true` ist. Das ist der
  Sinn der Regel: Sie garantiert Komfort zu den Zeiten, in denen er gebraucht wird.
- **`"nachtsperre_ueberschreiben": false`** (beim Einsatz für `Abend-Mitte` aktiv):
  Die Regel bleibt innerhalb der Nachtsperre stumm. Ihre Garantie gilt also nur
  **bis zum Sperren-Beginn** (19 Uhr): Vor dem Duschen wird rechtzeitig auf 42 °C
  vorgeheizt, kühlt der Boiler nach dem Duschen ab, wird nicht mehr nachgeheizt –
  nachts gäbe es dafür ohnehin kein PV und die Nachtsperre bleibt unangetastet.
  Letzte Komfort-Linie bleibt weiterhin der Notfallschutz (Prio 110, 3.11).
- Zwischen `min_temp_c` und `min_temp_c + hysterese_k` (Standard 0 K) tritt die
  Regel stumm zurück. Die Basisregel selbst erzeugt keinen AUS-Befehl; eine
  bestätigte PV-Quelle darf den laufenden Zyklus bis 48 °C weiterführen.
- **Rein additiv:** Die Regel kann nur *einschalten*, niemals blockieren. Ist die
  Garantie erfüllt, liefert sie keine Aktion – so schneidet sie Heizwünsche anderer
  Regeln (PV/CalcStart/Abweichung) nie weg. Die Abschaltung nach einem Garantie-
  Lauf übernimmt der normale Ausschaltpunkt (`min_temp_c + hysterese_k`).
- **Lernend:** Einträge mit `"fenster_aus_lernen": true` verschieben ihr Zeitfenster
  anhand des gelernten Zapfverhaltens (Kapitel 5.3). Klemmung: maximal 2 h früherer
  Start und 1 h späteres Ende gegenüber der Konfiguration.

Konfiguration: `mindest_temp.{aktiv, prioritaet, eintraege[].{name, temperaturfuehler,
min_temp_c, start_uhr, ende_uhr, hysterese_k, fenster_aus_lernen,
nachtsperre_ueberschreiben}}`

#### Zielkonflikt: die Abendgarantie endet genau vor dem Duschen (20.10.2026)

Die Abend-Garantie (`Abend-Mitte`, 17–22 Uhr, `nachtsperre_ueberschreiben: false`)
soll „vor dem Duschen warm" sichern. Sie endet aber mit der Nachtsperre
(19 Uhr). Damit ist das wirksame Garantiefenster **nur 17–19 Uhr** – die
Stunden 20–22 Uhr, in denen die Temperatur am tiefsten ist, sind nicht
gedeckt.

**Messung im Betriebslog (Dezember 2025, `Analyse/heizungsdaten.csv`,
Median je Stunde):**

| Stunde | `T_Mittig` | Anteil < 42 °C |
| --- | --- | --- |
| 17 | 44,7 °C | 11 % |
| 19 | 44,4 °C | 24 % |
| 20 | 42,3 °C | 47 % |
| 21 | 36,8 °C | 78 % |
| 22 | 33,7 °C | 90 % |

An **19 von 22 Tagen** lag `T_Mittig` am Abend unter 42 °C. Der Einbruch
beginnt um 20 Uhr – genau eine Stunde nach dem Ende der Garantie.

Die Heizkurve zeigt die Ursache: Der Boiler wird tagsüber auf 42–45 °C
geheizt (10–14 Uhr), hält bis 19 Uhr und kühlt dann **ohne Nachheizung**
auf 13 °C (`T_Unten`) bzw. 33 °C (`T_Mittig`) ab. Die Nachtsperre wirkt
so, wie sie soll (kein Nacht-Heizen ohne PV) – aber die *Abendgarantie
selbst* endet vor dem Punkt, an dem sie gebraucht wird.

**Konsequenz für die Simulation:** Der Konflikt ist eine
**Konfigurationsfrage, keine Logikfrage** – aber er hat **zwei**
Voraussetzungen, die beide erfüllt sein müssen.

**Nachgerechnet auf der kalibrierten Winterbasis (20.10.2026, 14 Tage,
`Analyse/sim`, `winter_wenig_pv`):**

| Variante | Netz kWh/Tag | h mitte < 40 °C | min mitte 20–22 h | Zyklen |
| --- | --- | --- | --- | --- |
| Basis | 9,41 | 184,1 | 36,6 | 40 |
| nur `nachtsperre_ueberschreiben: true` | 9,41 | 184,1 | 36,6 | 40 |
| nur Antizipation aus | 10,40 | **131,0** | **41,9** | 52 |
| **beides** | 10,40 | **131,0** | **41,9** | 52 |

1. **Die Abendgarantie allein bringt nichts.** Sie schaltet nur ein, wenn
   der Fühler bereits **unter** 42 °C liegt. Im Fenster 17–19 Uhr meldet
   sie „Garantie erfüllt" – der Fühler fällt erst **nach** 19 Uhr unter
   42 °C, und dann ist die Regel stumm. Das erklärt auch, warum die
   Regel im Log „ein=True" meldet, ohne dass ein Lauf entsteht.
   *Nachgewiesen im Modell:* Die Regel feuert ohnehin um **17:36–18:47
   Uhr** – mit verlängertem Fenster bis 22 Uhr ändert sich nichts.
2. **Der eigentliche Blocker ist die Start-Antizipation.** Sie verlangt,
   dass der freie Hub bis zum Ausschaltpunkt die Mindestlaufzeit
   rechtfertigt. Bei einer Heizrate von ~4,3 K/h (unten) und einem
   Obergrenzen-Hub von 1,0 K rechnet sie 15 min – die Mindestlaufzeit
   ist aber 60 min. Der Start wird blockiert (gemessen: „Start-
   Antizipation: hub zur Obergrenze nur 1.0K … 15min < 60min
   Mindestlaufzeit"). Das war der Hauptsperrgrund (4,2 h „Min. Pause"
   und ~7 h Antizipation über 14 Tage).

**Was die Lockerung kostet – und was sie bringt (alle Winterszenarien):**

| Szenario | Netz vorher → nachher | h mitte < 40 °C | min mitte 20–22 h |
| --- | --- | --- | --- |
| wenig PV | 9,41 → 10,40 kWh/Tag | 184 → 131 | 36,6 → 41,9 °C |
| Batterie leer | 9,66 → 10,65 kWh/Tag | 184 → 131 | 36,6 → 41,9 °C |
| Batterie voll | 9,53 → 10,52 kWh/Tag | 184 → 131 | 36,6 → 41,9 °C |
| wechselnd | 1,73 → 2,28 kWh/Tag | 198 → 154 | 35,5 → 40,5 °C |
| ohne PV (Starknebel) | 14,69 → 17,01 kWh/Tag | 273 → 148 | 32,7 → 41,4 °C |

Der Preis liegt bei **+1,0 kWh/Tag** im normalen Winter (+10 % Netzbezug,
WP-Anteil am Netz 56 % → 62 %). Der Nutzen: das **Abendminimum steigt
um 5,3 K auf 41,9 °C** – das ist der Zielwert der Garantie (42 °C).

**Wichtige Nebenwirkung einer globalen Abschaltung:** Im PV-reichen
September ersetzt die Antizipationslockerung die AdaptivePV-Läufe durch
Einspeisung-Läufe (2 → 9), die **nachts** starten. Das verschlechtert
den Komfort (96,5 → 103,1 h unter 40 °C). Nur in der **Kombination** mit
der Abendgarantie ist der September besser (67,3 h). Deshalb:

**Optionen (Nutzerentscheidung):**
1. **Gezielt** die Start-Antizipation für die Garantie-Regeln
   (MinTemp-*) entschärfen, global aber **anlassen**. Damit bleibt der
   PV-Schutz der AdaptivePV-/Einspeisung-Läufe erhalten und die
   Garantie bekommt ihre 60-Minuten-Läufe. Preis nach Messung:
   +1,0 kWh/Tag im Winter.
2. `nachtsperre_ueberschreiben: true` für `Abend-Mitte` **und** die
   Start-Antizipation global abschalten. Bringt im Winter denselben
   Effekt, kostet aber die Nebenwirkung im September.
3. `nachtsperre_start` später setzen (z. B. 22 Uhr). Deckt den
   Duschbereich, greift aber später.
4. Vorheiz-Ziel anheben (heute 42 °C): Mit 45–48 °C wäre um 21 Uhr
   Reserve vorhanden. Preis: derselbe wie Option 1, aber verteilt auf die
   Nachmittagsstunden, in denen das PV-Fenster noch offen ist.

##### Umsetzung (20.10.2026): Option 1 ist aktiv

Nutzerentscheidung: **„der Abendkomfort geht vor"**.

* Neues Config-Feld `sicherheit.start_vorhersage_ausnahme_regeln`
  (Liste von Regelnamen, Standard: leer = unverändertes Verhalten).
* Die Projektkonfiguration trägt `["CalcStart-Mittag",
  "CalcStart-Abend", "Notfallschutz"]` – die CalcStart-Regeln sind
  jetzt die Garantie (Abendkomfort) und dürfen nicht von der
  Start-Antizipation blockiert werden.
* Die Nachtsperre bleibt **unverändert** (19–8 Uhr). Die Abendgarantie
  feuert ohnehin um 17:36–18:47 Uhr, also innerhalb des erlaubten
  Fensters – ein verlängertes Garantiefenster bis 22 Uhr bringt
  nachweislich nichts (die Simulation liefert identische Zahlen).

**Messergebnis mit der Ausnahme (14 Tage je Szenario, gleicher Harness):**

| Szenario | Netz vorher → nachher | h mitte<40 °C | min mitte 20–22 h |
| --- | --- | --- | --- |
| wenig PV | 9,41 → 10,40 | 184 → 131 | 36,6 → **41,9 °C** |
| Batterie leer | 9,66 → 10,65 | 184 → 131 | 36,6 → **41,9 °C** |
| Batterie voll | 9,53 → 10,52 | 184 → 131 | 36,6 → **41,9 °C** |
| wechselnd | 1,63 → 2,28 | 199 → 154 | 35,2 → **40,5 °C** |
| ohne PV (Starknebel) | 14,69 → 17,01 | 273 → 148 | 32,7 → **41,4 °C** |
| September | 0,60 → 0,60 | 103 → 103 | 40,5 → 40,5 °C |

**Der September bleibt unberührt** – das ist der ganze Zweck der
gezielten Ausnahme. Preis: **+1,0 kWh/Tag** im Winter (≈ 120 kWh/Jahr
bei 120 Heiztagen, rund 36 €/Jahr).

##### Nebenbefund: die Simulation war strenger als der Betrieb

Beim Umsetzen fiel auf, dass der Harness `handle_compressor_on` **ohne**
`regel_name` aufrief (der Produktivcode in `main.py` übergibt ihn). Damit
rechnete die Antizipation in der Simulation **jeden** Start gegen die
vollen 60 min statt gegen die PV-Mindestlaufzeit (10 min) – die Simulation
war strenger als der Betrieb. Der Harness übergibt den Gewinner jetzt
ebenso. Folge: die September-Basis verschiebt sich von 96,5 auf 103,1 h
unter 40 °C – das ist die **Korrektur** der Simulation, keine Regression
im Betrieb.

### 3.6 Komfort — Prio 60

**Derzeit `aktiv=false`.** Den Komfort-Boden deckt CalcStart (42 °C, 3.2);
MinTemp ist derzeit ohne Einträge. Der frühere „Komfort-Notfall" ist als
eigenständige Regel **Notfallschutz** (Prio 110, 3.11) ausgekoppelt.

- **Komfort:** unten ≤ 38 °C UND etwas PV (≥ 50 W) → EIN

### 3.7 Forecast — Prio 57

Nimmt die Wh/m²-Prognose von MORGEN (Richtung bewusst so gewählt):

- **Morgen schlecht** (≤ 800 Wh/m²): heute vorheizen (bis `t_vorheiz_ab_c` = 42 °C)
  im Fenster 8–19 Uhr – also bis zum Nachtsperren-Beginn
- **Morgen gut** (≥ 3000 Wh/m²): zwischen 11–15 Uhr nicht unnötig heizen – morgen
  kommt wieder PV-Strom

**Energie-Quellen-Gate fürs Vorheizen:** Die Regel ist quellenblind gewesen und
heizte notfalls mit Batterie-/Netzstrom. Jetzt gilt für den EIN-Wunsch:

- **PV-Direkt**: echte Netzeinspeisung ≥ `pv_einspeisung_min_watt` (50 W), oder
- **Batterie**: SOC ≥ `soc_min_prozent` (90 %) UND keine nennenswerter Netzkauf
  (Einspeisung ≥ `vorheiz_max_netzbezug_watt`, −50 W)
- Ist beides nicht erfüllt, wartet die Regel (stumm, kein AUS) – niedriger
  priorisierte Regeln wie Abweichung entscheiden weiter. Mit
  `vorheiz_netz_erlaubt: true` stellt man das alte Verhalten (Netzstrom erlaubt)
  wieder her. Die Sparen-Entscheidung (AUS) braucht keine Quelle.
- Sicherheitsnetz bleibt der Notfallschutz (Prio 110, 3.11): Fällt oben ≤ 36 °C,
  heizt er auch nachts – unabhängig vom Quellen-Gate.

### 3.8 AdaptivePV — Prio 78

Dynamische Einspeise-Schwelle statt fester Werte (wirkt auch ohne konfigurierte
`pv_regeln`, z. B. Basis 300 W):

- Boiler kalt (unten < 35 °C) → aggressiver (Schwelle × 0.7)
- Boiler warm (unten > 38 °C) → konservativer (× 1.5), bis `tmax_c`
- Sehr sonniger HEUTE-Tag → Schwelle × 2 (warten lohnt sich)
- Schlechter Tag (< 1000 Wh/m²) → Schwelle × 0.5 (jede Gelegenheit nutzen)
- Im **Sommermodus** wird `tmax_c` abgesenkt (48 → 46 °C)

### 3.9 Zeitfenster — Prio 53

**Derzeit `aktiv=false`** (von AdaptivePV abgelöst).

16–17 Uhr mit mindestens 410 W PV-Einspeisung heizen, solange der mittlere Fühler
unter 50 °C bleibt. Klassisches „nutz den Tag"-Backup.

### 3.10 Abweichung — Prio 47

Grundregel: **unterer Fühler** vs. Solltemperatur (aktiv **42 °C**). Der untere
Fühler ist der kälteste Punkt und der Frühindikator für „Boiler entladen"
(Zapfung bringt Kaltwasser unten ein); „oben" bleibt durch die Schichtung lange
warm. Regelfühler ist konfigurierbar (`temperaturfuehler`).

- EIN, wenn `soll − temp ≥ einschalten_bei_abweichung_k` (aktiv **+4,9 K**)
- AUS, wenn `soll − temp ≤ ausschalten_bei_abweichung_k` (aktiv **+0,0 K**)
- **Schichtungsschutz:** Ist `oben ≥ schichtung_min_oben_c` (Default 42 °C),
  entscheidet `schichtung_erlaube_start`:
  - `false`: es wird **NICHT** geheizt – die Regel wartet. Verhindert
    die sinnlosen Morgen-Netzläufe bei geschichtetem Boiler (oben heiß, unten kalt).
  - `true` (**aktiv seit 28.09.2026**): Warmstart mit Deckel – oben darf nur
    um `schichtung_max_steig_k` (aktiv **1 K**) steigen. Grund: Bei `oben 57.8 °C`
    / `unten 23.7 °C` (Log 28.09.) blockierte `false` jeden Start – der untere Boiler
    blieb dauerhaft kalt, weil *keine* Regel den Schichtungs-Check umgehen konnte.
  ⚠️ Dieser Zweig liegt **vor** dem Quellen-Gate: bei `true` kann also auch ohne
  PV/Batterie geheizt werden.
- Bademodus erhöht die CalcStart-Ziele (+3 K); der Urlaubsmodus ist ein eigener Start-Sperrmodus unmittelbar unter dem Notfallschutz (Standard Prio 109)

**Messbefund (15.09., 3 Wochen Entscheidungslog) – Begründung der Deployment-Werte:**
410 von 435 Abweichungs-Entscheidungen fielen in 8–9 Uhr (direkt nach der
Nachtsperre); **237** davon bei `oben ≥ 42 °C` und **alle ohne PV/Batterie-Quelle**
(385 von 393 Lauf-Einträgen netzgespeist). Neun Läufe heizten den unteren Bereich
mit 0 W Einspeisung über 47–62 min bis ≥ 40 °C. Deshalb `schichtung_erlaube_start:
false`. Gegenprobe: An Tagen mit auch kaltem Oberteil (35–40 °C) bleibt der
normale Pfad aktiv – dort ist Heizen richtig.

**Quellen-Gate mit Tiefenschutz** (`quelle_warten`, default true): Die Regel war
tagsueber quellenblind und heizte bei Durchkuehlung mit Netzstrom. Jetzt:

- Normalfall: EIN nur mit echter PV-Einspeisung (>= 50 W) oder voller Batterie
  ohne Netzkauf - sonst wartet die Regel (stumm, kein AUS)
- **Tiefenschutz**: `solltemperatur_c - netz_notfall_offset_k` (Default 8 K, **aktiv 12 K**)
  wird die Waermepumpe trotz Netzstrom erlaubt - der Boiler kuehlt nie ganz
  durch, nur weil keine Sonne scheint. Begründung für 12 K: nach der Nachtsperre liegt „unten"
  regelmäßig bei ≈ 33 °C, wodurch die 8-K-Schwelle (36 °C) **jeden Morgen**
  auslöste – eine „Notfall“-Grenze, die im Normalbetrieb greift, ist keine
  Notfall-Grenze.
- Mit `quelle_warten: false` stellt man das alte quellenblinde Verhalten her

**PV-Warten-Overlay bei guter Tagesprognose** (`pv_warten_*`, default aktiv):
Bekämpft die Mehrfach messbare „ZU FRUEH“-Phänomene (morgens mit Netzstrom
heizen, kurze Zeit später steht PV-Überschuss bereit). Wenn heute eine sehr
gute Tagesprognose vorliegt, verzichtet die Abweichungs-Regel morgens (bis
`pv_warten_bis_uhr`, default 12 Uhr, exklusiv = ab 13 Uhr wieder normal) auf
den Netzstart - auch unter der Tiefenschutz-Schwelle. Absicherungen:

- Effektive Prognose = `forecast_today_wh_qm × fc_ratio`, erst ab
  `pv_warten_forecast_schwelle_wh_qm` wird gewartet. Default 2.500 Wh/m²,
  **aktiv 1.200 Wh/m²**: auch mäßige Sonnentage sollen erst PV abwarten,
  statt morgens Netzstrom zu verbrauchen.
- `pv_warten_aktiv: false` schaltet das Overlay komplett ab
- Unter `pv_warten_unten_min_c` (default 20 °C) gilt als „echt kalt“
  und es wird sofort (Netz) geheizt

---

### 3.11 Notfallschutz / Wochenende / Legionellen (Prio 110 / 100 / 90)

Diese drei Regeln stehen über allen PV-/Komfort-Regeln (Kapitel 2) und haben
je einen eigenen Zweck:

- **Notfallschutz (110)** – reiner Schutzleiter: `oben ≤ 36 °C` heizt **vor allen
  Sperren** (Wochenende, Nachtsperre). Die Abschaltung (`oben ≥ 38 °C`) gilt
  **nur für den eigenen Lauf** – ein von Komfort/PV gestarteter Lauf wird nicht
  abgewürgt. Spätestens bis `bis_uhr` (22 Uhr), nachts gesperrt; ein Start
  erfolgt nur, wenn die Mindestlaufzeit vorher endet (Ausnahme: angekündigte
  Legionellenfahrt).
- **Wochenende (100)** – blockiert **Starts** vor `fruehestens_uhr` (9 Uhr),
  auch den Legionellen-Start; die Fahrt wird ab 9 Uhr nachgeholt. Ein *laufender*
  Zyklus wird nicht abgewürgt (die Regel bleibt dann stumm, `einschalten=None`).
- **Legionellen (90)** – Prophylaxe 1×/Woche (bevorzugt Donnerstag, spätestens
  Samstag), Ziel `target_temp_c` 60 °C, Limit `legionellen_max_temp_c` 65 °C.
  Während der Fahrt hebt sie das Boiler-Limit von 48 auf 65 °C an (sonst bräche
  der 48-°C-Puffer die Prophylaxe ab). Start bevorzugt mit PV
  (`pv_start_min_watt` 500 W) oder voller Batterie; `spaeteste_start_uhr` 16 Uhr,
  `max_tage_ohne_lauf` 14 als Sicherheitsnetz. Das Zeitlimit
  `max_duration_hours` (Standard 24 h, 0 = aufgehoben) ist nur der Notausstieg
  gegen einen endlos laufenden Lauf; ein Abbruch daran gilt als
  „unvollständig" und lässt einen Nachversuch zu (Kap. 5.3 in
  `STEUERUNGSMODI.md`). Die Prophylaxe respektiert die **Nachtsperre** (19–8
  Uhr) auch während einer laufenden Fahrt: nachts pausiert sie, der
  Nachversuch läuft am nächsten Tag weiter (persistiert im Legionellenplan).

## 4. Übergreifende Mechanismen

### 4.1 Nachtsperre (19–8 Uhr)

Blockiert alle *Einschaltpunkte*. Bewusste Ausnahmen (Garantien):

1. Notfallschutz (oben ≤ 36 °C) — Prio 110 (eigenständige Regel; der frühere
   „Komfort-Notfall" ist dorthin ausgekoppelt)
2. Mindest-Temp-Garantien innerhalb ihrer Fenster **mit
   `"nachtsperre_ueberschreiben": true`** — Prio 65 (Default)
   - Ausnahme: Einträge mit `false` (z. B. Abend-Mitte) feuern nicht in der
     Sperre – ihre Garantie endet mit dem Sperren-Beginn, damit nach dem
     Abend-Duschen kein Nacht-Heizen ohne PV mehr passiert.

Laufende Heizzyklen werden nicht hart unterbrochen; die Abschaltlogik arbeitet
weiter mit dem Ausschaltpunkt der Gewinner-Regel. **Ausnahme Legionellen:**
Die Prophylaxe ist selbst die Gewinner-Regel (Prio 90) und liefert ab
Sperrenbeginn `einschalten=None` — sie heizt nachts nicht weiter, wird als
`legionellen_unvollstaendig` vorgemerkt und am nächsten Tag fortgesetzt
(Kap. 3.11).

### 4.2 Sommermodus (Dauer-Sonne)

Zählt aufeinanderfolgende Tage, an denen heute+morgen+übermorgen jeweils ≥
2000 Wh/m² prognostiziert sind (`logic_utils.evaluate_sommer_modus`, max. eine
Bewertung pro Kalendertag, Rücksetzung bei jeder schlechten Prognose). Nach
3 Tagen aktiviert er zwei Absenkungen:

| Wirkung | Offset | Ziel |
|---|---|---|
| Abweichungs-Soll | −3 K (42 → 39 °C) | Boiler nicht jeden Tag voll heizen |
| PV-Abschaltpunkte & AdaptivePV-tmax | −2 K (48 → 46 °C) | **Buffer wird bei Dauer-Sonne bewusst nicht voll geladen – Max-Temperatur minimiert** |

Klemmung: Der Abschaltpunkt bleibt mindestens 2 K über dem Einschaltpunkt.
Die Mindestgarantien (3.5) bleiben unberührt – Komfort geht vor.

### 4.3 Bademodus / Urlaubsmodus

Werden als Solltemperatur-Offsets auf die effektive Config angewendet, bevor die
Regeln laufen; alle Setpoints in der Statusanzeige zeigen die effektiven Werte.

### 4.4 Taktschutz

Zählt **echte Hardware-Schaltvorgänge** im letzten 60-min-Fenster
(`_hardware_wechsel_historie`). Reine Gewinnerwechsel werden separat als
`_wechsel_historie` diagnostisch aufgezeichnet, lösen aber keine zusätzliche
Pause aus. Ab `max_wechsel_pro_stunde` (8) wird die Mindestpause auf
`zusatz_pause_minuten` (15 min) verlängert; das harte Boiler-Maximum und die
Sicherheitsabschaltung gehen weiterhin vor.

Wichtig: Gezählt werden nur tatsächliche Hardware-Schaltvorgänge (z. B.
`AUS → EIN` oder `EIN → AUS`) – **nicht** jeder Loop-Durchlauf (~10 s). Ein
stabiler Gewinner über Stunden bleibt im hardware_seitigen Histogramm daher
ohne zusätzliche Takteinträge.

Zusätzlich flattersicher:

- **Gewinner-Debouncing**: Ein Wechsel zählt/loggt erst, wenn derselbe neue
  Gewinner **2× hintereinander** bewertet wurde (`_gewinner_debounce`). Grund:
  Mehrere Regeln teilen sich scharfe Kanten (Batterie-EIN bei `unten ≤ 42 °C`
  gegen Komfort-AUS bei `unten ≥ 42 °C`, SOC-Grenze 90 %) – Sensor-/SOC-Jitter
  dort erzeugte sonst Dutzende echte Wechsel pro Stunde. Ein-Sensor-Ticks
  bleiben jetzt ohne Wirkung; die Verzögerung eines echten Wechsels beträgt
  maximal einen Loop (~10 s).
- **Gewinner-Mindesthaltezeit** (`GEWINNER_MINDESTHALTE_MIN = 5 min`,
  `_gewinner_haltezeit_blockiert`): Ein einmal bestätigter Gewinner bleibt
  mindestens 5 min stehen, bevor ein **anderer** Gewinner übernehmen darf.
  Grund: Im Bestandslog flatterte der Notfallschutz am 03.09.2026 40×/30 min,
  weil `oben` zwischen 36,0 und 36,06 °C pendelte – der 2-Loop-Debounce ist
  gegen ein 0,06-K-Rauschen zu kurz. Ein Wechsel *auf denselben* Gewinner ist
  nie blockiert; die Sicherheits-Abschaltungen (Boiler-Max, Überhitzung,
  Not-Aus, Druck) liegen außerhalb dieser Wahl und greifen unverändert sofort.
- **Episode-Logging**: „Taktschutz aktiv" wird nur beim Übergang in die
  Episode gemeldet, „Taktschutz beendet" beim Verlassen – nicht mehr bei jedem
  Durchlauf. Die Meldung „verlängert Pause" erscheint max. alle 30 min.

### 4.5 Forecast-Frische und Heizraten

Forecast-Daten werden nach 12 Stunden ohne erfolgreichen Abruf als stale
markiert und für Prognose-, PV-Warte-, Sommer- und Legionellenregeln
neutralisiert. Die Start-Antizipation verwendet den Median der jüngsten drei
positiven Live-Heizraten. Der Status und das Entscheidungslog enthalten
`rate_confidence`, erwartete Laufzeit, Mindestlaufzeit und Puffer.


### 4.6 Hartes Boiler-Maximum & Ein-Sperre in Limitnaehe

**Zwei Schutzebenen, bewusst getrennt:**

| Ebene | Limit (normal / Legionellen) | Fühler | Zweck |
|---|---|---|---|
| **Überhitzungsschutz** | 58 / 65 °C | **`oben`** (fest) | Schutz des Boiler-Oberteils – greift **unabhängig von den Regeln**, auch gegen Regelfehler |
| **Boiler-Maximum** | 48 / 65 °C | `boiler_max_fuehler` = **`"unten"`** | Brauchwasser-/PV-Puffer-Ziel am unteren Fühler |

**Warum das Boiler-Maximum auf `"unten"` bleibt (Entscheidung):** Ein 48-°C-Deckel
auf `oben` würde den Normalbetrieb brechen. Messung Oktober 2026 (Kompressor
läuft, ohne Legionellen): `oben` liegt im Mittel bei **47,4 °C** (max 54,2 °C)
und ist in **32 %** der Zeit ≥ 48 °C, während `unten` erst bei ~40,8 °C steht –
normale Schichtung, z. B. nach einer Zapfung. Ein `oben`-Deckel bei 48 würde
dieses Nachheizen abschneiden und den Boiler am Limit takten. **Der Schutz des
oberen Bereichs ist Aufgabe des Überhitzungsschutzes** (58/65 °C). Die Option
`"max"` (heißester Fühler) bleibt konfigurierbar, ändert aber das
Abschaltverhalten (dann zählt der heißeste Fühler, und die 2-Zonen-Ausnahme der
Ein-Sperre entfällt).

**Legionellen-Anhebung (`_erhoehtes_legionellen_limit`):** Während einer Fahrt
**und danach** bleibt das Limit auf `legionellen_max_temp_c` (65 °C) angehoben –
**für Boiler-Maximum und Überhitzungsschutz gemeinsam** (sonst würde ein Start
bei `oben` 60 °C sofort am 58er-Schutz abgebrochen). Die Anhebung endet, wenn

- der Zeitnachlauf abgelaufen ist (`sicherheit.legionellen_nachlauf_min`,
  180 min) **und**
- der Boiler `oben` das normale Limit **deutlich unterschritten** hat
  (`max_temp_c − boiler_max_hysterese_k` = **46 °C**),

spätestens aber nach `LEGIONELLEN_ABKUEHL_MAX_H` (12 h). So bleibt der Boiler
nach der Prophylaxe nutzbar (er kühlt nur passiv ab) und das 48-°C-Limit greift
erst wieder, wenn er wirklich abgekühlt ist. `legionellen_nachlauf_min = 0`
schaltet die Anhebung nach der Fahrt komplett ab.

1. **Abschaltung (nachtraeglich):** Erreicht der Fuehler 48 C, wird der Kompressor
   sofort ausgeschaltet - auch wenn dadurch die Mindestlaufzeit gebrochen wird.
   Zusätzlich wird die Kuehlschwelle `boiler_max_blockiert = max_temp_c -
   boiler_max_hysterese_k` (= 46 C) gesetzt: Ein Neustart ist erst wieder
   moeglich, wenn der Fuehler die Schwelle unterschreitet. Zwei Faelle, bewusst
   getrennt (Sperrfamilien in `blocking_codes.py`): Stand die Gewinner-Regel
   ohnehin schon auf AUS, ist der Abschluss **planmaessig**
   (`boiler_max_erreicht`) und die anschliessende Kuehlphase
   (`Boiler-Maximum-Kuehlphase ...`) ebenso Normalzustand - beide bleiben in
   Log, WebApp (`blocking_kind: info`) und `blocked` sichtbar, aber **ohne
   Telegram-Alarm**. Nur der echte Eingriff gegen den Regelwillen alarmiert
   (`boiler_max`).
2. **Ein-Sperre im Naecherbereich (proaktiv, seit Incident 26.08.2026):** Schon
   **vor** dem Einschalten greift `boiler_max_ein_abstand_k` (aktiv **3.0 K**):
   Liegt der Fuehler bei >= max_temp_c - Abstand (= 45 C), wird kein EIN mehr
   ausgeloest, sondern nur der Blocking-Reason „Boiler-Max-Naehe ..." gesetzt.
   Hintergrund: Startet die WP knapp unter dem Limit, erreicht sie es noch
   innerhalb der Mindestlaufzeit -> Kurzlauf mit gebrochener Laufzeit und
   anschliessend verschenkter Puffer durch die Kuehlphase (im Incident lief die WP
   bei unten 47,94 C genau 2 min und loeste dann BOILERMAX-AUS aus).

Die Ein-Sperre gilt dauerhaft im Naecherbereich (unabhaengig vom
Kuehlschwellen-Flag) und hebt sich automatisch auf, sobald wieder >= 3 K Luft
zum Limit bestehen. Sonderfall bleibt erlaubt: oben warm (48,7 C) / unten kalt
(30 C) -> EIN, weil nur der Bezugsfuehler zaehlt.

**Vorausschauende Vermeidung (seit der Log-Analyse, Config `sicherheit`):**
Die statische Ein-Sperre ist um zwei dynamische Schutzschichten ergaenzt:
- **EIN-Antizipation** (`start_vorhersage_aktiv`): Vor jedem Start wird
  `Hub/Rate` gegen die Mindestlaufzeit gerechnet. Reicht der freie Hub bis zum
  Ausschaltpunkt nicht, um Mindestlaufzeit + `start_vorhersage_puffer_min` zu
  fuellen, wird **nicht** eingeschaltet (`reason=start_vorhersage`) - die
  beobachteten 6-10-Minuten-Kurzlaeufe am Limit entfallen, statt in den
  erzwungenen Laufzeit-Bruch/Kuehlphase zu laufen. Fuer die Start-ERLAUBNIS
  gilt seit Oktober 2026 eine eigene, laengere Messlatte
  (`start_vorhersage_mindestlaufzeit_min`, 25 min): Vorher zaehlte die kurze
  PV-Mindestlaufzeit (10 min), wodurch geplante 9-14-Minuten-Starts am
  Boiler-Maximum entstanden.
- **Ausnahme fuer Garantie-Regeln** (`start_vorhersage_ausnahme_regeln`):
  Regelnamen in dieser Liste sind von der EIN-Antizipation ausgenommen.
  Grund (Nutzerentscheidung 20.10.2026, "der Abendkomfort geht vor"): Die
  Antizipation blockierte die Mindest-Temperatur-Garantien immer - bei
  ~4,3 K/h Heizrate und 1,0 K freiem Hub rechnet sie 15 min gegen 60 min
  Mindestlaufzeit. Im Winter blieb das Abendminimum (20-22 Uhr) dadurch bei
  36,6 C; mit der Ausnahme sind es 41,9 C. Preis: +1,0 kWh/Tag im
  Winter. Die PV-Regeln bleiben geschuetzt (global abgeschaltet wuerde die
  Einspeisung nachts starten).
- **AUS-Vorhersage** (`overshoot_vorhersage_aktiv`, `overshoot_rate_schwelle_c_h`,
  `overshoot_reserve_k`): Hat die Regel den Abschaltpunkt erreicht und wuerde
  die Mindestlaufzeit den Fuehler mit der aktuellen Rate ueber die Obergrenze
  treiben, wird **vorher** abgeschaltet (`reason=overshoot_vorhersage`) - statt
  bei 49 C den Bruch zu erleben. **Befund 18.10.2026:** Der Zweig feuert
  konstruktiv nur, wenn die Regel ihren Ausschaltpunkt schon erreicht hat - der
  Lauf hat sein Ziel also erfuellt. Liegt die Prognose nur knapp ueber dem Limit
  (`overshoot_warn_zusatz_k`, 2 K), ist das ein **planmaessiges Ende**: INFO,
  eigener Info-Code `overshoot_planmaessig` (kein Telegram-Alarm). Deutliche
  Ueberschreitungen bleiben Warnung mit Alarm. Im Log 14.09.–18.10.2026 waren
  5 von 9 Abschaltungen Fehlausloesungen - u. a. eine Legionellenfahrt, die bei
  `unten` 41,7 C mit der Prognose „68,5 C" abgewuergt wurde.

Die Rate stammt aus der Live-Messung (`state.control._rate_messung`), dem
Saisonmittel der Lern-Engine (`heat_rates[<Saison>].avg`) oder dem gelernten
letzten Zyklus; `rate_fallback_c_h` gilt nur, wenn keine dieser Quellen
verfuegbar ist. Seit dem Befund vom 18.10.2026 unterliegen **alle** Quellen
denselben Grenzen wie das Lernen (`learning_engine.LearningConfig`): Ein Zyklus
unter `heating_rate_lern_min_minuten` (30 min) liefert keine Rate, und keine
Rate liegt ueber `heating_rate_max_c_h` (6 C/h). Vorher rechneten
EIN-Antizipation und AUS-Vorhersage mit der ungekappten Rate des letzten
Zyklus - im Betriebslog 18.10.2026 mit 35,79 C/h, obwohl die Lern-Engine genau
diesen Wert verworfen hatte ("zu kurz fuer die Rate", Mittel blieb 5,45):
"unten 48,0C + 46min x 35C/h -> 74,9C" (real blieb der Speicher bei 48,8 C)
beendete einen planmaessigen Lauf nach 13,5 von 60 min Mindestlaufzeit, und der
Schichtungs-Start um 18:30 (Hub 12,5 K, Scheinlaufzeit 21 min) blieb gesperrt.
Der Telegram-Alarm „Boiler-Max-Naehe“ wird auf 1x/Tag gedrosselt (frueher bis
zu 38x/Woche).

### 4.7 Taktungs-Reduktion: PV-Weiterlauf-Band & Hysterese-Sparen (3.2)

- **PV-Weiterlauf-Band** (`zyklus.pv_weiterlauf_abschalt_delay_min`, default
  3 min): Will eine PV-Regel waehrend eines laufenden Zyklus wegen „PV zu
  wenig“ abschalten, wird das AUS fuer die Delay-Minuten zurueckgehalten
  (Wolke). Erst danach greift der AUS-Wunsch. Temperatur-bedingte AUS bleiben
  sofort wirksam.
- **AdaptivePV-Hysterese-Sparen** (`adaptive_pv.sparen_hysterese_k`, default
  1 K; `adaptive_pv.hysterese_forecast_schwelle_wh_qm`, default 2500 Wh/m²):
  Bei sehr guter HEUTE-Prognose wird die EIN-Grenze gesenkt (43→42 C) - die WP
  startet tiefer und laeuft laenger statt oben-nahe zu takten.

### 4.8 Schutzschichten gegen Kurzlaeufe (Befund Oktober 2026)

Auswertung der Zyklen 01.-15.10.2026: 41 von 84 Zyklen waren kuerzer als
20 min, 32 davon endeten hart am Boiler-Maximum. Vier Massnahmen:

- **PV-Einschaltgrenze** (`einspeisung.einschalten_bis_c` und
  `adaptive_pv.einschalten_bis_c`, beide **43 C**): Neu wird nur noch unterhalb
  dieser Temperatur gestartet. Vorher startete AdaptivePV bei 45 C
  (`tmax_c − 3`) und die Einspeisungs-Regel ganz ohne Untergrenze - der
  Speicher sprang in 9-14 min auf 48 C und der Zyklus riss ab.
- **Start-Antizipation mit 25-Minuten-Messlatte**
  (`sicherheit.start_vorhersage_mindestlaufzeit_min`): Fuer die Start-Erlaubnis
  zaehlt nicht mehr die kurze PV-Mindestlaufzeit (10 min), sondern ein
  Mindesthub von 25 min. Netz-Laeufe bleiben bei 60 min.
- **Oberer-Fuehler-Deckel** (`oben_max_start_c`, **55 C** in AdaptivePV und
  Einspeisung): Der Boiler-Max-Bezugsfuehler ist `unten`; stand `oben` schon
  kurz vor der Ueberhitzung (Log 12.10.: 57,1 C), startete die PV dennoch.
  Jetzt kein Start mehr bei `oben >= 55 C`.
  **Im Aus-Zustand heisst das `einschalten=None` ("kein
  Start"), nicht `False`** (Befund 18.10.2026): Als AUS-Gewinner verdeckte der
  Deckel sonst die rangniedrigeren Heizregeln - im Betriebslog 18:29:54 stand
  `oben` 61,6 C (Legionellen-Nachlauf) und `unten` 37,0 C nach einer Zapfung,
  SOC 96 %, 263 W Batterieleistung; die Abweichung (47) wollte mit Batterie den
  Schichtungs-Start (Obergrenze oben 62,6 C), AdaptivePV (78) verhinderte ihn
  35 min lang, bis `unten` auf 22,2 C gefallen war. Laeuft der Kompressor,
  bleibt der Deckel ein AUS (Ueberhitzungs-Bremse des laufenden PV-Zyklus).

- **Schichtungs-Start-Sperre** (`handle_compressor_on`): Lag `oben` bereits
  auf/ueber `schichtung_oben_max`, wurde trotzdem gestartet und der Lauf 48 s
  spaeter in `handle_compressor_off` abgewuergt (Log 15.10., 18:38). Jetzt
  wird der Start von vornherein abgelehnt.
- **CalcStart zaehlt als quellengesteuerter Lauf** (`_ist_pv_gesteuerter_lauf`):
  CalcStart startete im Log 14.09.–18.10.2026 **8 Laeufe**, galt aber nie als
  quellenabhaengig – also galten die vollen 60 min Mindestlaufzeit, obwohl der
  Lauf am 18.10. sein Ziel (48 °C) nach 13,5 min erreicht hatte und nur noch
  durch die Overshoot-Vorhersage beendet wurde. Jetzt entscheidet die
  Startquelle (`state.control.source_at_start`): PV/Batterie → kurze
  PV-Mindestlaufzeit (10 min), Netz-Notfall oder unbekannte Quelle → volle.
- **Start-Sperren nennen ihren Grund nur bei Startwunsch**
  (`_merke_start_sperre`): Die Start-Schutzregeln setzten ihren Sperrtext auch
  dann, wenn keine Regel heizen wollte (Gewinner sagt AUS) und ueberschrieben
  damit den `blocking_reason = None`-Zweig. Im Log 14.09.–18.10.2026 standen
  51 Statuszeilen mit „Info: Start-Antizipation", waehrend der eigentliche
  Grund (AdaptivePV: „Speicher oben voll") fehlte.

---

## 5. Selbstlernen (`learning_engine.py`, Persistenz: `learning_data.json`)

### 5.1 Saisonal gelernte Heizrate

Jeder abgeschlossene Heizzyklus (>5 min) liefert °C/h am unteren Fühler; gleitender
Mittelwert getrennt nach Winter / Frühling / Sommer / Herbst (ab 3 Zyklen aktiv).
Der Altbestand `transition` bleibt als Fallback für Frühling/Herbst erhalten,
bis diese Buckets eigene Samples haben. Die Mitten-Rate wird getrennt gelernt
(`avg_mitte`) statt starr mit Faktor 0,67 abgeleitet.
CalcStart nutzt die Rate für die Vorlaufzeit-Berechnung – die Steuerung lernt also,
*wie schnell* ihr Boiler in der jeweiligen Jahreszeit ist.

**Robustifizierung (12/2026):**
- Erster Sample pro Saison nur gedämpft (50 % Default + 50 % Messung).
- Sprungbegrenzung: Zielwert je Zyklus auf ±20 % des bisherigen Werts geklemmt,
  bevor die EWMA mittelt (unten und mitte).
- Fehlende Sensorwerte werden nicht als 0,0 °C interpretiert; der Zyklus zählt
  dann nicht zur Rate.
- Eine plausible Zapfung **während** des Zyklus schließt ihn vom Raten- und
  Modelllernen aus.
- Zusätzlich kalibriert die Engine online einen **Leistungsfaktor** des
  thermischen Speichermodells (`speicher_leistung_faktor`, EWMA aus
  Vorhersagefehlern, geklemmt 0,5–1,8); die Etappen-Simulation wendet ihn an.

**Befund 18.10.2026 (nur echte Aufwärmvorgänge zählen):** Die Zyklus-Rate wird
technisch auf mindestens 0,1 K geklemmt. Zyklen, in denen der Fühler gefallen
ist (Zapfung während des Laufs, Abkühlphase), liefen dadurch als „0,54 C/h"
bzw. „0,0 C/h" in den Mittelwert – im Betriebslog 14.09.–18.10.2026 waren das
11-Minuten-Zyklen mit fallender Temperatur und ein 1215-Minuten-„Zyklus" mit
0,0 C/h. Ein solcher Eintrag senkt den Mittelwert bei `alpha=0,1` um 10 %.
Deshalb zählt ein Zyklus nur noch, wenn der Fühler um mindestens
`heating_rate_min_anstieg_k` (0,5 K) gestiegen ist; die Lernmeldung nennt den
Grund (`zu kurz`, `keine Aufwaermung (unten -1,7K)`, `Anstieg 0,3K < 0,5K`).

### 5.2 Gelernte Zapf-Zeit (Zielzeit)

Erkannte Warmwasser-Zapfungen aktualisieren die durchschnittliche erste
Abend-Zapfzeit (`learned_target_hour`, EWMA). `get_learned_target_hour()`
liefert sie **nur** dann an CalcStart, wenn das Qualitäts-Gate
(`_abend_zapfqualitaet_ok`) ausreichende, aktuelle und eng gestreute plausible
Abend-Zapfungen im passenden Tagtyp bestätigt (Standard: ≥6 Ereignisse in
≤30 Tagen, Stunden-Streuung ≤1,5 h). Sonst liefert der Getter `None`; CalcStart
fällt dann auf die konfigurierte Etappen-Zielzeit `Abend.ziel_uhr` (Live:
18:00) zurück. Der rohe EWMA bleibt über `/status`
(`learned_target_hour_zuverlaessig`, `learned_target_hour_wirksam`) sichtbar,
änderte die Zielzeit aber nicht.

Die wirksame CalcStart-Zielzeit ist bei verlässlicher Lernung
**Zapfzeit − `calculated_start.ziel_vorlauf_h`** (Standard/Live 1,0 h).
Beispiel: Zapfzeit 18:30 → Zielzeit 17:30. Der Vorlauf gibt Reserve für
Streuung der echten Zapfzeit und Fehler der Heizzeit-Schätzung. `0` stellt
das alte Verhalten „Zielzeit = Zapfzeit“ wieder her; der Rückfall 18:00 wird
nie um den Vorlauf verschoben.

**Befund 18.10.2026 (Zapfung wird über ein Fenster verfolgt):** Das Ereignis
wurde beim ERSTEN Sample über der Schwelle abgeschlossen und mit diesem
Ein-Sample-Delta gespeichert. Im Betriebslog 14.09.–18.10.2026 hatten dadurch
26 von 27 Ereignissen einen gewichteten Abfall < 1 K (die meisten exakt
0,50 K = Schwellwert) – und der 10-Minuten-Cooldown verschluckte danach die
ECHTE Zapfung: Am 18.10. wurde um 18:28 „gew. 0,56K" gelernt, während der
Speicher von 41,8 auf 22,2 °C fiel. Jetzt:

* Der Vorgang wird bis zur Ruhe (`usage_event_ruhe_min`, 5 min ohne neuen
  Abfall) bzw. maximal `usage_event_fenster_max_min` (20 min) verfolgt; der
  Zeitstempel bleibt der **Beginn** des Abfalls, gespeichert wird der maximale
  Abfall ab Beginn.
* Gelernt wird nur ein **plausibler** Vorgang: die *steile Phase* (Flanke
  ≥ `usage_event_min_slope_k_min`, 1 K/min) muss mindestens
  `usage_event_min_drop_k` (2 K) bewegt haben. Damit fallen Sensorrauschen
  (kleiner Abfall) und das langsame Abkühlen nach einem Lauf (große Summe,
  flache Flanke) heraus – beide werden protokolliert („nur protokolliert"),
  verändern die Zielzeit aber nicht. Ebenso nutzen die gelernten Morgen-/Abend-
  Fenster und die CalcStart-Zeitkorrektur nur plausible Ereignisse.
* Der Cooldown zählt ab dem **Ende** des Vorgangs, nicht ab dessen Beginn.

### 5.3 Gelerntes Abend-Fenster (neu)

`get_learned_evening_window()` bestimmt aus allen Zapfungen der letzten 14 Tage
die früheste und späteste Zapfzeit (inkl. 1.5 h Vorlauf / 0.75 h Nachlauf, ab
4 Ereignissen aktiv). **Perzentile statt min/max (12/2026):** Bei ≥6 Ereignissen
entscheiden das 10- bzw. 90-Perzentil – ein einzelner Ausreißer weitet das
Fenster nicht mehr sofort aus. Die Zielzeit selbst lernt nur aus den Bändern
05–12 Uhr (Morgen), 11–17 Uhr (Mittag, seit 12.12.2026) und 16–24 Uhr
(Abend); die Bänder morgen/mittag überlappen an den Rändern, die Zuordnung
priorisiert mittag/abend. Mittags-, Abend- und Morgen-Zielzeit werden
zusätzlich getrennt nach
Werktag/Wochenende gelernt. MindestTemp-Einträge mit `"fenster_aus_lernen": true`
(das Abend-Fenster ist per Default so konfiguriert) passen ihren Zeitraum
dynamisch an: Duscht der Haushalt z. B. regelmäßig schon ab 18 Uhr, beginnt die
Garantie entsprechend früher – geklemmt auf max. 2 h früher / 1 h später als die
statische Konfiguration.


### 5.4 Quellen-Attribution je Heizzyklus

Die Quelle eines Zyklus wird **beim Start** festgehalten
(`state.control.source_at_start`, Werte `PV` / `Batterie` / `Netz` aus
`energy_source`) und landet als Spalte `quelle` in `csv log/zyklen.csv`.
Fehlt der Startwert (Alt-Datensatz), greift ein **Regelname-Fallback**
(`cycle_logging._quelle`): `AdaptivePV`/`Einspeisung`/`PV_*` → `pv`,
`Batterie` → `batterie`, alle übrigen Regeln (Legionellen, Notfallschutz,
Abweichung, CalcStart, Komfort, Zeitfenster, Wochenende, API) → `netz`,
sonst `unbekannt`.

> ⚠️ Das ist **nicht** dieselbe Kennzahl wie der Energie-Split im
> Entscheidungslog (`entscheidungs_log.kpis`, sichtbar unter `/status` → `kpi`).
> Der rechnet je Regelzyklus aus `feedin`/`batpower` und kennt
> `pv` / `batterie` / `netz` / `unklar` (Schwellen in `constants.py`).
> Der Regelname-Fallback in `zyklen.csv` kann deshalb von der gemessenen
> Quelle abweichen (Beispiel: ein `Abweichung`-Lauf wird ohne
> `source_at_start` als `netz` geführt, obwohl er real überwiegend aus PV lief).

Daraus entsteht der Laufzeit-Split ("Wie viel deiner Warmwasser-Waerme kam
wirklich aus PV?") plus die **Zu-frueh-Erkennung**: Endet ein Nicht-PV-Zyklus
und kommen binnen 45 min doch >800 W Einspeisung, wird das als verfruehter
start gezaehlt (`zu_frueh_events`). Sichtbar ueber `/status`
(`quellen`, `forecast_ratio`, `surplus_stunden`,
`surplus_profil`) und als Karten "Selbstlernen" / "Ueberschuss-Profil"
im Dashboard (webapp/index.html).

### 5.5 Forecast-Kalibrierung (Haus-spezifischer Langfehler)

Taeglich ab 20 Uhr wird das Verhaeltnis *tatsaechlich erzeugte Tagesenergie*
(Wh, integriert aus `powerdc1 + powerdc2`) / *Tagesprognose*
(Wh/m2 x Arrayflaeche) als EWMA (alpha=0.3) gelernt und auf 0.3-2.0
geklemmt. Ab 3 Tageswerten multipliziert dieser Faktor die HEUTE-
Prognose in CalcStart UND AdaptivePV - ein Haus mit dauerhaft zu optimistischem
Solcast lernt das in ~3 Tagen und wartet realistischer. Tage ohne brauchbare
Prognose (<1000 Wh/m2) oder mit Datenluecken (<50 Wh Surplus) werden
uebersprungen.

**Der Zaehler ist die Erzeugung, nicht der Wechselstromausgang.**
`acpower` ist Haus + Netz und liefert nachts ~250 W, obwohl die Sonne
nicht scheint; die Erzeugung steht in `state.solar.pv_erzeugung`
(`powerdc1 + powerdc2`). Befund 20.10.2026: `priority_control_logic` gab
`pv_erzeugung_watt` an `learning_engine.update()` nicht weiter - die
Engine zaehlte deshalb den Hausverbrauch als Erzeugung, der Quotient
blieb dauerhaft zu klein (im Winter am unteren Klemmwert 0,3) und die
Prognose wurde systematisch zu pessimistisch bewertet.

### 5.6 Surplus-Stundenprofil (Verbrauchsbewusstsein / Mittagsstromtief)

Die Engine sampelt stuendlich den **Hausverbrauch** (`acpower − feedin`) - aber
nur bei AUSgeschaltetem Kompressor, also das reine Haushaltsmuster (Kochen um
12 Uhr, Waschen am Abend). Ab 5 Samples je Stunde und 4 brauchbaren Stunden
steht das Profil zur Verfuegung.

**Begriff:** „Mittagsstromtief" = Stunden mit hohem **Haushaltsstrom**-Verbrauch.
Es sind **nicht** die gelernten Zapfungen (Warmwasser); die laufen als eigener
Lerntrack (`usage_events`, `zapfmenge`). Der interne Schluesselname
`mittagstief_*` ist historisch gewachsen.

Erkannt wird ein Tief, wenn der Verbrauch einer Stunde sowohl die absolute
Schwelle (`mittagstief_schwelle_w`, Default 800 W) als auch `Median der
Tagesstunden × mittagstief_relativ_faktor` (Default 1,4) ueberschreitet -
sonst gaelte eine konstante Grundlast als Dauer-Tief.

CalcStart zaehlt diese Stunden zwischen jetzt und Zielzeit nur zu 75% als
Heizzeit: Der Start verfrueht sich, die WP erreicht Soll VOR dem Tief,
pausiert waehrenddessen natuerlich (Komfort-AUS) und bedient die Zapfzeit
trotzdem. Im Log als `| Mittagsstromtief 12-13 Uhr`.

### 5.7 Persistenz, Sensorfilter und Lern-Diagnose (12/2026)

**Persistenz (`learning_data.json`):**
- Der Loader ist **generisch** (`_learning_data_aus_raw`): Alle
  `LearningData`-Felder werden aus der JSON restauriert; fehlende Felder
  erhalten ihre Dataclass-Defaults, Fremdfelder werden ignoriert. Damit
  kann kein Feld wie früher die Zapfmenge beim Neustart verloren gehen
  (Roundtrip-Test über alle Felder). Spezialbehandlungen bleiben:
  Heat-Rate-Sanitisierung, Surplus-Pruning, Tagesbilanz-Filter (nur mit
  `saison`), Start-Korrektur-Migration, Config-Key-Filterung.
- `surplus_by_hour` wird auf die letzten **28 Tage** begrenzt (Laden +
  Tageswechsel) statt unbegrenzt zu wachsen.
- **Tages-Akkumulatoren** (PV-/Surplus-/Haus-Wh, Messsekunden,
  Kalibrier-Datum, offene Zu-frueh-Fenster) werden persistiert und beim
  Start nur restauriert, wenn sie zum heutigen Tag gehören; zusätzlich
  alle 300 s synchronisiert und der Vortag für die Bilanzierung nach
  Mitternacht bereitgehalten.
- Zapf-Peak ist das **90-Perzentil der letzten 30** plausiblen Zapfungen
  (statt monotonem Maximum); die Zapfmenge nutzt die echte Spreizung
  `T_oben_vor - T_kalt` (Fallback 45 K).

**Konsistenz (Forecast/Komfort):**
- Die Nachtsperre der Komfort-Erkennung kommt aus der Config
  (`sicherheit.nachtsperre_*`, Fallback 19–8 Uhr); der Komfort-Bonus nutzt
  `comfort_bonus_schwellwert`/`comfort_bonus_vorlauf_h` statt fester Werte.
- `forecast_ratio` wird einheitlich auf die Config-Grenzen **0,3–2,0**
  geklemmt (Getter, Drift-Warnung, Kalibrierung).
- Im PV-Fenster ersetzen vorhandene Stunden-Korrekturfaktoren den globalen
  `fc_ratio` – keine Doppelkorrektur derselben Prognoseabweichung.
- Das Stundenprofil mittelt echte Tagesmittel (Summe/Zähler je Tag+Stunde)
  und wird erst ab 3 Tagen freigegeben.

**Sensorfilter vor Lernentscheidungen:**
- `SensorManager` liefert den **Median-of-3** aufeinanderfolgender
  Rohlesungen je Sensor (einzelne Glitches werden unterdrückt).
- `LearningEngine.update()` verwirft Werte außerhalb −20…100 °C als `None`,
  bevor Zapfungs-, Raten- oder Komfort-Entscheidungen sie sehen.

**Lern-Diagnose:** `get_lernstand_drift()` liefert zusätzlich zu
`warnungen`/`anzahl` ein `details`-Dict: Alter der letzten Zapfung/zyklus/
Tagesbilanz, Heizraten (unten+mitte) je Saison, Faktor-Sättigung des
Speichermodells und Residuen der letzten Zyklen gegen die gelernte Rate.
Über `/status` (`lernstand_drift`) sichtbar.

---

## 6. Datenfluss (Kurzüberblick)

```
Solax-API ─► state.solar (feedinpower/batpower/soc/acpower, forecast_today/tomorrow/day2)
Sensoren  ─► state.sensors (t_oben/t_mittig/t_unten/t_verd)
                │
                ▼
main.check_periodic_tasks ─► evaluate_sommer_modus (Tageszähler)
                │
                ▼
pcl.determine_mode_and_setpoints
    ├─ learning_engine.update()          (Zyklen + Zapfungen lernen)
    ├─ effektive Config                  (Bad/Urlaub/Sommer-Offsets inkl. PV-Cap)
    ├─ bewerte_alle_regeln(...)          (alle Regeln, soc/battery/learned window inkl.)
    └─ Gewinner ─► handle_compressor_on/off (Setpoints, Mindestlaufzeiten)
                │
                ▼
api.py / webapp / telegram      (Modus, aktive Regel, alle Ergebnisse, Lerndaten)
```

---

## 7. Konfigurationsreferenz (Auszug)

Alle Schlüssel liegen in `wp_steuerung_parameter.json` (partiell ladbar – fehlende
Schlüssel nehmen ihre Defaults an, siehe `json_config.py`):

```jsonc
{
  "sicherheit":   { "max_temp_c": 48, "boiler_max_fuehler": "unten", "boiler_max_hysterese_k": 2.0, "boiler_max_ein_abstand_k": 3.0, "nachtsperre_start": 19, "nachtsperre_ende": 8, "start_vorhersage_aktiv": true, "start_vorhersage_puffer_min": 1.0, "start_vorhersage_mindestlaufzeit_min": 25,
    "start_vorhersage_ausnahme_regeln": ["CalcStart-Mittag", "CalcStart-Abend", "Notfallschutz"], "ueberhitzung_c": 58, "notfall_c": 36, "legionellen_nachlauf_min": 180 },
  "abweichung":   { "solltemperatur_c": 42, "einschalten_bei_abweichung_k": 4.9, "ausschalten_bei_abweichung_k": 0.0, "schichtung_min_oben_c": 42, "schichtung_netz_max_oben_c": 45, "pv_warten_aktiv": true, "pv_warten_forecast_schwelle_wh_qm": 1200, "pv_warten_bis_uhr": 12, "pv_warten_unten_min_c": 20 },
  "einspeisung":  { "einspeisegrenze_watt": 7500, "weiterlauf_ab_watt": 6500, "ausschalten_bei_c": 48, "einschalten_bis_c": 43, "oben_max_start_c": 55 },
  "zyklus":       { "mindestlaufzeit_minuten": 60, "mindestpausenzeit_minuten": 30, "pv_min_laufzeit_minuten": 10, "pv_weiterlauf_abschalt_delay_min": 3.0 },
  "batterie":     { "aktiv": false, "min_soc_prozent": 90, "max_netzbezug_watt": -50 },
  "adaptive_pv":  { "base_threshold_watt": 300, "tmax_c": 48, "einschalten_bis_c": 43, "oben_max_start_c": 55, "sparen_hysterese_k": 1.0, "hysterese_forecast_schwelle_wh_qm": 2500 },
  "calculated_start": { "solltemperatur_c": 42, "target_uhr": 18, "ziel_vorlauf_h": 1.0, "netz_fallback_erlaubt": true, "netz_fallback_ab_uhr": 12,
    "etappen": [ { "name": "Mittag", "ziel_uhr": 12, "netz_fallback_ab_uhr": 10 }, { "name": "Abend", "ziel_uhr": 18, "netz_fallback_ab_uhr": 16 } ],
    "netz_einschalten_ab_k": 1.0, "notfall_mindestdefizit_k": 1.0 },
  "mindest_temp": { "eintraege": [ /* Fuehler+Fenster+min_temp_c+fenster_aus_lernen+nachtsperre_ueberschreiben */ ] },
  "sommer_modus": { "temperatur_offset_c": -3.0, "pv_ausschalt_offset_c": -2.0 },
  "legionellen":  { "aktiv": true, "target_temp_c": 60, "legionellen_max_temp_c": 65, "max_duration_hours": 24, "bevorzugter_tag": 4, "letzter_tag": 6, "start_uhr": 8, "spaeteste_start_uhr": 16, "probezeit_minuten": 10, "probezeit_min_temp_c": 55 }
}
```

> Die Liste ist ein **Auszug**. Maßgeblich ist immer
> `wp_steuerung_parameter.json`; fehlende Schlüssel nehmen ihre Defaults aus
> `json_config.py` an. Werte mit dem Zusatz „aktiv" oben im Text entsprechen
> genau dieser Datei (Stand des letzten Reviews).

## 8. Tests

Die Logik ist durch Unit-/Integrationstests abgedeckt (`tests/`), u. a.:

- `test_einspeisung.py` – Netzlimit-Regel: EIN/Weiterlauf/AUS/Nachtsperre/Priorität
- `test_batterie.py` – SOC-/Netzbezug-Gates, Schonung, Vorrang der PV-Regeln
- `test_mindesttemp.py` – Garantien inkl. Nachtsperren-Bypass und Additivität
- `test_mindesttemp_nachtsperre_bypass.py` – `nachtsperre_ueberschreiben=false`:
  Abend-Garantie (42 °C) endet mit dem Sperren-Beginn, kein Nacht-Heizen
- `test_zapf_fenster.py` – Lernfenster: Berechnung, Klemmung, Durchreichung
- `test_sommer_pv_cap.py` – Sommer-Absenkung der PV-Ziele ohne Garantie-Verletzung
- `test_calcstart_nachtsperre.py` – Konflikt-Erkennung Zielzeit ↔ Nachtsperre
