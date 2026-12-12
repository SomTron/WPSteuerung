#!/bin/sh
# wp-manager.sh - Management script for WPSteuerung
# Located in Updater repo, targets ../Steuerung (relative to script location)
#
# v1.21: Neue Option 28 (Gesamt-Analyse-Paket): alle Datenarten (Log,
#       Error-Log, Heizdaten-CSV, Entscheidungslog inkl. Tages-KPIs, Zyklen,
#       Lernstand) in EINEM ZIP fuer eine waehlbare Spanne (Zahl = letzte
#       N Tage, Default 30; JJJJ-MM = Kalendermonat) statt fuenf
#       Einzel-Uploads. gesamtpaket.py schneidet je Zeile aufs Fenster und
#       legt MANIFEST.json bei (Ist-Zeitraum je Art, enthaltene Git-Revs,
#       SHA-256 je Datei, aktuelle Revision) - ehrlich statt "letzter Monat"
#       zu behaupten, wenn das Log nur 14 Tage vorhaelt. datenbestand kennt
#       neu die Art "errorlog" und nimmt die Tages-KPI-Datei mit.
# v1.20: Startfehler sichtbar. Ein Fehler VOR dem Logging-Setup (Befund
#       30.11.2026: ImportError beim Skriptstart) stand nur im Journal, die
#       Steuerung hing in der 10-s-Neustartschleife. main.py schreibt ihn jetzt
#       nach letzter_startfehler.txt (startfehler_meldung.py). Der Header zeigt
#       eine Warnzeile (rot, solange danach kein Betriebs-Snapshot entstand;
#       grau, sobald die Steuerung wieder laeuft), neue Option 27 zeigt den
#       Traceback und loescht die Meldung auf Wunsch.
# v1.19: Neue Option 26 (Entwicklungswerkzeuge entfernen). Seit der Trennung
#       der Abhaengigkeiten (requirements.txt = Laufzeit, requirements-dev.txt
#       = Werkzeuge) bleiben auf einem bereits eingerichteten Pi die alten
#       Werkzeuge installiert: pip install entfernt nichts. ruff/mypy/pytest
#       belegen auf einem 512-MB-Geraet zweistelligen RAM und werden im
#       Betrieb nie benoetigt. Die Option zeigt, was installiert ist, und
#       entfernt es nach Rueckfrage gezielt aus dem venv.
# v1.18: Die Upload-Optionen (9/14/16/18/21) luden NICHTS hoch. Die Rueckfrage
#       `read upload_reply` erbte das stdin der Schleife (`done < archivee.txt`)
#       und las deshalb die naechste Zeile der Archivliste statt der Eingabe:
#       sofort "Upload abgebrochen", ohne auf eine Antwort zu warten; bei
#       mehreren Archiven fehlte danach sogar ein Eintrag. Die Liste kommt
#       jetzt ueber FD 3 (`read -r archiv <&3` / `done 3< datei`).
#       Ausserdem: Fortschrittsbalken am Terminal, Dauer in der Erfolgsmeldung,
#       konfigurierbares Zeitlimit (WPS_UPLOAD_MAX_TIME, Standard 1800 s statt
#       hart 300 s) und die HTTP-Antwort von catbox im Fehlerfall (curl -f ist
#       entfallen, sonst waere die Antwort leer). Die Bau-Phase des Archivs
#       wird angekuendigt - sie dauert auf dem Pi Minuten und war bisher
#       vollkommen stumm ("haengt das?").
#       den Fuehler als DEFEKT verworfen, Regeln behandeln ihn als nicht
#       verfuegbar). Header zeigt Modi-Zustand (modi_zustand.json), Option 17
#       zaehlt die Endgruende der angezeigten Zyklen inkl. reason_code=unbekannt.
#       Banner-Version auf v1.16 nachgezogen (hing auf v1.13 trotz v1.15).
# v1.17: Option 15 zeigt 8 Tage statt 72 h. Dafuer wurde das Entscheidungslog
#       vergroessert (Rotations-Schwelle 2 MB -> 8 MB, Lese-Deckel 5000 ->
#       20000 Zeilen) und ein Lese-Cache ergaenzt, damit die 5-s-Statusabfrage
#       die Dateien nicht jedes Mal neu von der SD-Karte liest.
# v1.15: Option 25 installiert Steuerung/wpsteuerung.service nach
#       /etc/systemd/system. Bisher installierte KEIN Skript diese Unit,
#       die Doku sagte "selbst anlegen" - auf dem Pi lief eine handgebaute
#       aeltere Unit ohne EnvironmentFile (WPS_API_KEY wurde nie gelesen,
#       alle Schreibrouten 503) und ohne RestartPreventExitStatus=42 (der
#       Not-Aus waere per Restart=always nach 10 s aufgehoben worden).
#       Option 24 verweist bei fehlender EnvironmentFile-Zeile auf 25.
# v1.14: Option 24 (API-Schluessel) erzeugt, zeigt, rotiert und entfernt
#       WPS_API_KEY atomar in /etc/wpssteuerung/api.env und prueft das
#       Ergebnis gegen den laufenden Dienst. Bisher nur von Hand moeglich.
#       show_control_health las WPS_API_KEY aus der Menue-Umgebung statt
#       aus der Datei und meldete deshalb IMMER "nicht gesetzt".
# v1.13: Strg+C beendet nur noch die aktuelle Ansicht statt den Manager
#       (Trap ohne exit); Header-Cache (TTL 20 s, nach Zustandsaenderungen
#       verworfen); Remote-Zeile kennzeichnet den Vergleich als "laut lokalem
#       Ref" statt einen veralteten Stand als "aktuell" auszugeben; Option 4
#       kehrt ueber den Launcher direkt in den (dann aktuellen) Manager
#       zurueck; unguarded 'clear' entfernt.
# v1.12: Sicheres Fast-Forward ohne Datenverlust, verifizierte Serviceaktionen,
#       Produktionsstatus mit Kompressor/Zyklen/Datenalter, 24-h-Fehler-/OOM-
#       Diagnose, Analyse-Untermenue und zentraler Datenschutz-Upload.
# v1.10: Neue Option 19 (Lauf-Status/letzte Abstuerze aus letzter_lauf.json) und
#       Status-Zeile "Letzter Lauf" im Kopf - macht OOM-Kills/Crashes sichtbar,
#       die vorher nur im Kernel-Journal standen. Banner-Version nachgezogen.
# v1.9: Neue Optionen 17 (zyklen.csv anzeigen) und 18 (Upload der
#       Analyse-Zylen-CSV) - Kompressor-Zyklen direkt vom PI abrufen/teilen.
# v1.8: Neue Optionen 15 (Entscheidungs-Log anzeigen) und 16 (Upload
#       entscheidungs_log.jsonl) - Detailansicht der Regelentscheidungen.
# v1.7: Option 10 behandelte blockierende Runtime-Dateien; v1.12 ersetzte das
#       Verwerfen durch Snapshot + kontrollierten Abbruch.
# v1.6: Farb-Fix (%b statt %s bei Service/VPN-Status - zeigte vorher rohe \033-Codes),
#       lokale-Aenderungen-Zaehler nur noch getrackte Dateien (-uno).
# v1.5: CYAN-Farbe ergänzt (war vorher nicht definiert), informativer Status-Header
#       (Uptime, RAM, Git-Diff, Temperatur, Disk, letzter Fehler), Eingabevalidierung,
#       Fehlerbehandlung bei Upload / Self-Update / Service-Steuerung, neue Option 13.

SCRIPT_DIR="${WPS_MANAGER_SCRIPT_DIR:-$(cd "$(dirname "$0")" && pwd)}"
REPO_ROOT="${WPS_MANAGER_REPO_ROOT:-$(dirname "$SCRIPT_DIR")}"
MANAGER_REPO=$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)
[ -n "$MANAGER_REPO" ] || MANAGER_REPO="$REPO_ROOT"
TARGET_DIR="$REPO_ROOT/Steuerung"
# Version aus dem Changelog-Kopf dieser Datei ableiten (hoechste v1.x-Zeile).
# Vorher stand die Version fest im Banner - und lief dabei nach: der Code
# war schon v1.17, das Banner zeigte v1.16. Genau das ist zweimal
# passiert (siehe Changelog). Abgeleitet kann sie nicht mehr driften.
MANAGER_VERSION=$(grep -oE '^# v1\.[0-9]+' "$SCRIPT_DIR/wp-manager-menu.sh" 2>/dev/null \
    | grep -oE 'v1\.[0-9]+' | sort -V | tail -1)
[ -n "$MANAGER_VERSION" ] || MANAGER_VERSION="v1.0"
# Log-/CSV-Pfade: produktiv unter /var/log/wps, CSV direkt im Steuerungs-CWD.
LOG_FILE="${WPS_LOG_FILE:-/var/log/wps/heizungssteuerung.log}"
ERROR_LOG_FILE="${WPS_ERROR_LOG_FILE:-/var/log/wps/error.log}"
HEATING_CSV="${WPS_HEATING_CSV:-$TARGET_DIR/csv log/heizungsdaten.csv}"
CYCLE_CSV="${WPS_CYCLE_CSV:-$TARGET_DIR/csv log/zyklen.csv}"
LEARNING_JSON="${WPS_LEARNING_JSON:-$TARGET_DIR/learning_data.json}"
[ -f "$LOG_FILE" ] || LOG_FILE="$TARGET_DIR/heizungssteuerung.log"
[ -f "$ERROR_LOG_FILE" ] || ERROR_LOG_FILE="$TARGET_DIR/error.log"

# Farben (leer, wenn Ausgabe kein Terminal ist, z.B. bei Piping)
if [ -t 1 ]; then
    RED='\033[0;31m'
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    BLUE='\033[0;34m'
    CYAN='\033[0;36m'
    DIM='\033[2m'
    NC='\033[0m'
else
    RED=''; GREEN=''; YELLOW=''; BLUE=''; CYAN=''; DIM=''; NC=''
fi

# Hilfsfunktionen -------------------------------------------------------------

# Bytes menschenlesbar formatieren (für RAM-Anzeige)
fmt_bytes() {
    b=$1
    case "$b" in
        ''|*[!0-9]*) echo "n/a"; return ;;
    esac
    if [ "$b" -ge 1073741824 ]; then
        echo "$((b / 1073741824)) GB"
    elif [ "$b" -ge 1048576 ]; then
        echo "$((b / 1048576)) MB"
    elif [ "$b" -ge 1024 ]; then
        echo "$((b / 1024)) KB"
    else
        echo "$b B"
    fi
}

# Prüft, ob die Eingabe eine positive Ganzzahl ist
is_number() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}

# Fragt interaktiv eine Zahl ab und validiert sie.
#   $1 = Beschriftung des Prompts
#   $2 = Standardwert
#   $3 = kleinster erlaubter Wert   (Default 1)
#   $4 = groesster erlaubter Wert   (Default: praktisch unbegrenzt)
#   $5 = Bezeichnung fuer Meldungen (Default "Anzahl")
# Das Ergebnis wird absichtlich ueber die globale Variable ZAHL_ANTWORT
# zurueckgegeben und nicht per stdout: eine Command-Substitution wuerde sonst
# auch den Prompt verschlucken, den der Benutzer sehen muss.
# Enter uebernimmt den Standard, nicht-numerische und leere Werte fallen
# kontrolliert zurueck, und ein Sicherheitsdeckel verhindert, dass ein
# versehentliches 8000000 die komplette Konsole blockiert.
frage_zahl() {
    _fq_label="$1"
    _fq_default="$2"
    _fq_min="${3:-1}"
    _fq_max="${4:-}"
    _fq_einheit="${5:-Anzahl}"
    case "$_fq_max" in
        ''|*[!0-9]*) _fq_max=999999999 ;;
    esac
    case "$_fq_min" in
        ''|*[!0-9]*) _fq_min=1 ;;
    esac
    if [ "$_fq_min" -le 0 ]; then
        _fq_min=1
    fi
    # %b statt %s: das Label enthaelt die ANSI-Farbcodes als literales
    # "\033[..." (siehe CYAN/NC oben). printf interpretiert Escapes nur im
    # FORMAT-String, nicht in %s-Argumenten - mit %s erschien deshalb
    # "\033[0;36m" als Text in der Ausgabe (Befund Betriebslog 02.10.2026).
    printf "%b" "$_fq_label"
    if ! IFS= read -r _fq_wert; then
        _fq_wert=""
    fi
    _fq_wert="${_fq_wert:-$_fq_default}"
    # Kurze Pause, damit der Benutzer die Meldung im Betrieb lesen kann.
    # Im Test wird sie ueber WPS_MANAGER_NO_SLEEP abgeschaltet: die Meldung
    # bleibt unveraendert, nur die Wartezeit entfaellt.
    _fq_sleep="sleep 1"
    if [ "${WPS_MANAGER_NO_SLEEP:-0}" = "1" ]; then
        _fq_sleep=":"
    fi
    if ! is_number "$_fq_wert"; then
        printf "${RED}'%s' ist keine Zahl - verwende Standardwert %s.${NC}\n" \
            "$_fq_wert" "$_fq_default"
        _fq_wert="$_fq_default"
        $_fq_sleep
    elif [ "$_fq_wert" -lt "$_fq_min" ]; then
        printf "${RED}%s muss groesser als %s sein - verwende Standardwert %s.${NC}\n" \
            "$_fq_einheit" "$((_fq_min - 1))" "$_fq_default"
        _fq_wert="$_fq_default"
        $_fq_sleep
    elif [ "$_fq_wert" -gt "$_fq_max" ]; then
        printf "${YELLOW}%s wird auf %s begrenzt.${NC}\n" "$_fq_einheit" "$_fq_max"
        _fq_wert="$_fq_max"
    fi
    ZAHL_ANTWORT="$_fq_wert"
}

# Spezialfall fuer den Anzeigeumfang: Zeilenzahl mit Sicherheitsdeckel, damit
# ein Tippfehler nicht die komplette Konsole blockiert.
#   $1 = Beschriftung des Prompts, $2 = Standardwert (Default 200)
frage_zeilen() {
    _fzz_max="${WPS_MAX_LOG_LINES:-20000}"
    case "$_fzz_max" in
        ''|*[!0-9]*) _fzz_max=20000 ;;
    esac
    if [ "$_fzz_max" -le 0 ]; then
        _fzz_max=20000
    fi
    frage_zahl "$1" "$2" 1 "$_fzz_max" "Anzahl"
    ZEILEN_ANTWORT="$ZAHL_ANTWORT"
}

# Voraussetzungen einmal pruefen. Ohne python3/git ist der Manager nicht
# arbeitsfaehig; curl/gzip werden nur fuer die Upload-Optionen gebraucht.
preflight() {
    fehlend=""
    for tool in python3 git; do
        command -v "$tool" >/dev/null 2>&1 || fehlend="$fehlend $tool"
    done
    if [ -n "$fehlend" ]; then
        printf "%s\n" "WP-Manager FEHLER" >&2
        printf "Fehlende Pflichtprogramme:%s\n" "$fehlend" >&2
        printf "Bitte nachinstallieren, dann erneut starten.\n" >&2
        exit 1
    fi
    for tool in curl gzip; do
        command -v "$tool" >/dev/null 2>&1 || \
            printf "Hinweis: '%s' fehlt - die Upload-Optionen (9/14/16/18/21) sind dann nicht nutzbar.\n" "$tool" >&2
    done
    return 0
}

# Strg+C beendet NUR die aktuelle Ansicht, nicht den Manager.
#
# Vorher rief der Trap 'menu_abbruch' mit 'exit 130' auf. Da SIGINT an die
# ganze Prozessgruppe geht, beendete ein Strg+C in 'tail -f' (Option 1) oder
# in 'more' (jede Log-Ansicht) den MENUEPROZESS selbst - man landete auf der
# Shell und musste den Manager neu starten. Das war die gemeldete
# Beschwerde: nach jeder Ansicht aus dem Manager geschmissen werden.
#
# TERM bleibt bewusst fatal: ein 'kill' von aussen soll den Manager beenden.
CTRL_C_GEDRUECKT=0
menu_abbruch() {
    CTRL_C_GEDRUECKT=1
    printf "\n${DIM}Strg+C beendet nur die aktuelle Ansicht - zurueck im Menue.${NC}\n"
    printf "${DIM}Zum Beenden: Option 0.${NC}\n"
}

menu_beenden() {
    printf "\n\nMenue beendet.\n"
    exit 0
}

# Pager mit Fallback: 'more' fehlt auf manchen Systemen.
zeige() {
    if command -v more >/dev/null 2>&1; then
        more
    else
        cat
    fi
}

status_value() {
    printf '%s\n' "$MANAGER_STATUS" | sed -n "s/^$1=//p" | head -n 1
}

# Legt lokale, versionierte Aenderungen als Patch + Statusliste ab. Es wird
# bewusst weder gestasht noch verworfen: Der Benutzer entscheidet selbst ueber
# Commit, stash oder manuelle Zusammenfuehrung.
backup_local_changes() {
    repo="$1"
    stamp=$(date '+%Y%m%d-%H%M%S')-$$
    git_dir=$(cd "$repo" && git rev-parse --git-dir 2>/dev/null) || return 1
    case "$git_dir" in
        /*) ;;
        *) git_dir="$repo/$git_dir" ;;
    esac
    backup_dir="$git_dir/wp-manager-backups/$stamp"
    mkdir -p "$backup_dir" || return 1
    git -C "$repo" status --porcelain=v1 > "$backup_dir/status.txt" || return 1
    git -C "$repo" diff --binary HEAD -- > "$backup_dir/tracked-changes.patch" || return 1
    # Untracked Dateien (z.B. neue Logs) sind nicht im Patch enthalten.
    # Sie werden deshalb zusaetzlich als Tarball gesichert.
    if git -C "$repo" ls-files --others --exclude-standard -z \
        | timeout 30 tar -C "$repo" --null -T - -czf "$backup_dir/untracked-files.tar.gz" 2>/dev/null; then
        printf 'untracked Dateien: %s (siehe untracked-files.tar.gz)\n' \
            "$(tar -tzf "$backup_dir/untracked-files.tar.gz" 2>/dev/null | wc -l | tr -d ' ')" \
            > "$backup_dir/untracked-info.txt"
    else
        printf 'keine untracked Dateien oder tar nicht verfuegbar\n' \
            > "$backup_dir/untracked-info.txt"
    fi
    printf '%s\n' "$backup_dir"
}

# Fuehrt nur Fast-Forward-Updates aus. Lokale Aenderungen werden gesichert und
# blockieren den Updateversuch; so kann kein Update still Daten vernichten.
safe_manager_update() {
    repo="$1"
    if [ -n "$(git -C "$repo" status --porcelain -uno 2>/dev/null)" ]; then
        backup_dir=$(backup_local_changes "$repo") || {
            printf "${RED}✗ Lokale Änderungen konnten nicht gesichert werden.${NC}\n"
            return 1
        }
        printf "${YELLOW}Update blockiert: lokale getrackte Änderungen vorhanden.${NC}\n"
        git -C "$repo" status --short -uno | head -n 10 | sed 's/^/   /'
        printf "Snapshot: %s\n" "$backup_dir"
        printf "Bitte Änderungen committen/stashen oder manuell sichern.\n"
        return 1
    fi
    branch=$(git -C "$repo" symbolic-ref --quiet --short HEAD 2>/dev/null || true)
    if [ -z "$branch" ]; then
        printf "${RED}Update blockiert: HEAD ist detached (kein Branch ausgecheckt).${NC}\n"
        printf "Bitte vorher auf einen Branch wechseln, z.B.:\n"
        printf "   git -C %s switch entwicklung\n" "$repo"
        return 1
    fi
    if ! git -C "$repo" rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then
        printf "${YELLOW}Hinweis: Branch '%s' hat kein Upstream.${NC}\n" "$branch"
    fi
    printf "Aktualisiere Branch '%s' (nur Fast-Forward)...\n" "$branch"
    old_commit=$(git -C "$repo" rev-parse --short HEAD 2>/dev/null) || return 1
    git -C "$repo" pull --ff-only || return 1
    new_commit=$(git -C "$repo" rev-parse --short HEAD 2>/dev/null) || return 1
    if [ "$old_commit" != "$new_commit" ]; then
        printf "${GREEN}✓ Update installiert: %s → %s.${NC}\n" "$old_commit" "$new_commit"
        return 10
    fi
    printf "${GREEN}✓ Bereits aktuell (%s).${NC}\n" "$new_commit"
    return 0
}

# Fuehrt systemctl aus und prueft danach den tatsaechlichen Endzustand. Fuer
# Start/Restart werden MainPID und NRestarts geprueft, damit ein sofortiger
# Crash-Loop nicht als Erfolg gemeldet wird.
verify_service_action() {
    action="$1"
    service_name="$2"
    old_pid=$(systemctl show "$service_name" -p MainPID --value 2>/dev/null)
    old_restarts=$(systemctl show "$service_name" -p NRestarts --value 2>/dev/null)
    case "$old_pid" in ''|*[!0-9]*) old_pid=0 ;; esac
    case "$old_restarts" in ''|*[!0-9]*) old_restarts=0 ;; esac

    if ! sudo systemctl "$action" "$service_name"; then
        printf "${RED}✗ systemctl %s ist fehlgeschlagen.${NC}\n" "$action"
        return 1
    fi
    case "$action" in
        start|restart) expected=active ;;
        stop) expected=inactive ;;
        *) return 2 ;;
    esac
    reached=1
    tries=0
    while [ "$tries" -lt 10 ]; do
        if systemctl is-active --quiet "$service_name"; then actual=active; else actual=inactive; fi
        if [ "$actual" = "$expected" ]; then reached=0; break; fi
        tries=$((tries + 1))
        sleep 1
    done
    if [ "$reached" -ne 0 ]; then
        printf "${RED}✗ Endzustand nach %s ist '%s', erwartet '%s'.${NC}\n" "$action" "$actual" "$expected"
        systemctl status "$service_name" --no-pager -l 2>/dev/null || true
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    fi

    sleep 2
    new_pid=$(systemctl show "$service_name" -p MainPID --value 2>/dev/null)
    new_restarts=$(systemctl show "$service_name" -p NRestarts --value 2>/dev/null)
    case "$new_pid" in ''|*[!0-9]*) new_pid=0 ;; esac
    case "$new_restarts" in ''|*[!0-9]*) new_restarts=0 ;; esac
    if [ "$action" = "stop" ] && [ "$new_pid" -ne 0 ]; then
        printf "${RED}✗ Service ist gestoppt, aber MainPID ist noch %s.${NC}\n" "$new_pid"
        return 1
    elif [ "$action" = "restart" ] && [ "$old_pid" -gt 0 ] && [ "$new_pid" -eq "$old_pid" ]; then
        printf "${RED}✗ Neustart hat die MainPID nicht gewechselt (%s).${NC}\n" "$new_pid"
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    elif [ "$action" != "stop" ] && [ "$new_pid" -le 0 ]; then
        printf "${RED}✗ Service ist aktiv, aber MainPID ist ungueltig (%s).${NC}\n" "$new_pid"
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    elif [ "$new_restarts" -gt "$old_restarts" ]; then
        printf "${RED}✗ Service ist in einen Neustart-Crash gelaufen (%s → %s).${NC}\n" "$old_restarts" "$new_restarts"
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    fi
    printf "${GREEN}✓ %s verifiziert: PID %s, NRestarts %s.${NC}\n" "$action" "$new_pid" "$new_restarts"
    return 0
}

# Einheitlicher, bewusst bestaetigungspflichtiger Catbox-Upload. Originaldaten
# werden nur in ein privates temporaeres Verzeichnis kopiert und danach geloescht.
#
# upload_fertig() bekommt eine fertige Datei (z. B. ein ZIP). Der restliche
# Teil (Groessengrenze, Rueckfrage, curl) ist fuer Einzeldatei und Datenbestand
# identisch - deshalb steckt er in dieser einen Funktion.
#
# Rueckfrage: `read` liest die Bestaetigung vom stdin des Aufrufers. Wer diese
# Funktion aus einer Schleife mit umgeleitetem stdin aufruft, muss die Liste
# ueber einen eigenen Filedeskriptor lesen (siehe upload_bestand, FD 3) -
# sonst kommt hier die naechste Listenzeile oder EOF an (Befund v1.18).
upload_fertig() {
    source_file="$1"
    label="$2"
    upload_name="$3"
    max_bytes="${WPS_UPLOAD_MAX_BYTES:-209715200}"
    # Zeitlimit fuer die gesamte Uebertragung. 300 s waren zu knapp: curl brach
    # dann OHNE Antwort von catbox ab (RC 28) - von aussen nicht von einem
    # Haenger zu unterscheiden. 0/leer wird abgewiesen.
    max_time="${WPS_UPLOAD_MAX_TIME:-1800}"
    case "$max_bytes" in
        ''|*[!0-9]*)
            printf "${RED}✗ WPS_UPLOAD_MAX_BYTES muss eine positive Ganzzahl sein.${NC}\n"
            return 1
            ;;
    esac
    if [ "$max_bytes" -le 0 ]; then
        printf "${RED}✗ WPS_UPLOAD_MAX_BYTES muss groesser als 0 sein.${NC}\n"
        return 1
    fi
    case "$max_time" in
        ''|*[!0-9]*)
            printf "${RED}✗ WPS_UPLOAD_MAX_TIME muss eine positive Ganzzahl (Sekunden) sein.${NC}\n"
            return 1
            ;;
    esac
    if [ "$max_time" -le 0 ]; then
        printf "${RED}✗ WPS_UPLOAD_MAX_TIME muss groesser als 0 sein.${NC}\n"
        return 1
    fi
    if [ ! -f "$source_file" ] || [ ! -r "$source_file" ]; then
        printf "${RED}✗ Datei nicht lesbar: %s${NC}\n" "$source_file"
        return 1
    fi
    file_size=$(wc -c < "$source_file" 2>/dev/null | tr -d ' ')
    case "$file_size" in
        ''|*[!0-9]*)
            printf "${RED}✗ Dateigröße konnte nicht ermittelt werden.${NC}\n"
            return 1
            ;;
    esac
    if [ "$file_size" -eq 0 ]; then
        printf "${RED}✗ Datei ist leer.${NC}\n"
        return 1
    fi
    if [ "$file_size" -gt "$max_bytes" ]; then
        printf "${RED}✗ Upload zu gross: %s Bytes (Limit %s).${NC}\n" "$file_size" "$max_bytes"
        return 1
    fi
    if ! command -v curl >/dev/null 2>&1; then
        printf "${RED}✗ Upload benoetigt curl.${NC}\n"
        return 1
    fi
    printf "${YELLOW}ACHTUNG: '%s' wird oeffentlich auf catbox.moe hochgeladen.${NC}\n" "$label"
    printf "Die Datei kann Betriebs-, Temperatur- und Entscheidungsdaten enthalten.\n"
    printf "URL ist ohne Login abrufbar. Upload jetzt ausfuehren? (j/N): "
    read -r upload_reply
    case "$upload_reply" in
        [Jj]*) ;;
        *) printf "Upload abgebrochen.\n"; return 0 ;;
    esac
    printf "Lade %s (%s) hoch - Zeitlimit %ss, Strg+C bricht ab.\n" \
        "$label" "$(du -h "$source_file" | cut -f1)" "$max_time"
    # Fortschritt nur am Terminal: sonst wuerde der Balken Logs mit
    # Wagenruecklauf-Updates fluten.
    if [ -t 2 ]; then
        curl_fortschritt="--progress-bar"
    else
        curl_fortschritt="-sS"
    fi
    start_ts=$(date +%s)
    # Kein -f: catbox schickt bei Fehlern einen Text (z. B. "File too large"),
    # den man sehen will. Der HTTP-Status kommt als letzte Zeile mit -w.
    curl_antwort=$(curl --connect-timeout 15 --max-time "$max_time" \
        $curl_fortschritt -w '\n%{http_code}' \
        -F 'reqtype=fileupload' -F "fileToUpload=@$source_file" \
        https://catbox.moe/user/api.php)
    curl_rc=$?
    dauer=$(( $(date +%s) - start_ts ))
    if [ "$curl_rc" -ne 0 ]; then
        printf "${RED}✗ Upload abgebrochen nach %ss (curl RC=%s).${NC}\n" "$dauer" "$curl_rc"
        printf "${DIM}  RC 28 = Zeitlimit (%ss) erreicht -> WPS_UPLOAD_MAX_TIME erhoehen\n" "$max_time"
        printf "  RC 6/7 = DNS/Verbindung, RC 35/55/56 = TLS/Uebertragung,\n${NC}"
        printf "${DIM}  RC 18/56 = Uebertragung unvollstaendig (erneut versuchen)${NC}\n"
        return 1
    fi
    http_code=$(printf '%s\n' "$curl_antwort" | tail -n 1 | tr -d '\r\n')
    antwort=$(printf '%s\n' "$curl_antwort" | sed '$d' | tr -d '\r')
    antwort_kurz=$(printf '%s' "$antwort" | tr -d '\n' | head -c 200)
    if [ "$http_code" != "200" ]; then
        printf "${RED}✗ Catbox antwortete mit HTTP %s nach %ss.${NC}\n" "$http_code" "$dauer"
        [ -n "$antwort_kurz" ] && printf "${RED}  Antwort: %s${NC}\n" "$antwort_kurz"
        case "$http_code" in
            413) printf "${DIM}  Datei zu gross fuer catbox (max. 200 MB).${NC}\n" ;;
            412|429|500|503) printf "${DIM}  catbox ist ausgelastet - spaeter erneut versuchen.${NC}\n" ;;
        esac
        return 1
    fi
    upload_url=$(printf '%s' "$antwort" | tr -d '\r\n')
    if ! printf '%s' "$upload_url" | grep -Eq '^https://files\.catbox\.moe/[A-Za-z0-9_-]+(\.[A-Za-z0-9]+)?$'; then
        printf "${RED}✗ Unerwartete Catbox-Antwort (HTTP %s) nach %ss: %s${NC}\n" \
            "$http_code" "$dauer" "$antwort_kurz"
        return 1
    fi
    printf "${GREEN}✓ Upload erfolgreich (%ss).${NC}\nURL: ${BLUE}%s${NC}\n" "$dauer" "$upload_url"
}

# Ladt eine einzelne Datei hoch (gzip-komprimiert).
#
# Subshell `( ... )`: Der Temp-Verzeichnis-Trap (0 1 2 3 15) bleibt so auf
# diese Funktion beschraenkt. Vorher ueberschrieb er die globalen Traps
# (`menu_abbruch`/`menu_beenden`) dauerhaft - nach dem ersten Upload beendete
# ein Strg+C den ganzen Manager statt nur der Ansicht.
upload_file() (
    source_file="$1"
    label="$2"
    if ! command -v gzip >/dev/null 2>&1; then
        printf "${RED}✗ Upload benoetigt gzip.${NC}\n"
        exit 1
    fi
    temp_dir=$(mktemp -d 2>/dev/null) || {
        printf "${RED}✗ Temporaeres Verzeichnis konnte nicht erstellt werden.${NC}\n"
        exit 1
    }
    trap 'rm -rf "$temp_dir"' 0 1 2 3 15
    base_name=$(basename "$source_file")
    upload_name="${base_name}.gz"
    if ! gzip -c "$source_file" > "$temp_dir/$upload_name"; then
        rm -rf "$temp_dir"
        printf "${RED}✗ Komprimierung fehlgeschlagen.${NC}\n"
        exit 1
    fi
    upload_fertig "$temp_dir/$upload_name" "$label" "$upload_name"
    upload_rc=$?
    rm -rf "$temp_dir"
    exit $upload_rc
)

# Laedt den VOLLSTAENDIGEN Datenbestand hoch - nicht nur die aktive Datei.
#
# Bei rotierenden Daten liegt die Historie in Dateien neben der aktiven:
# Log-Generationen (heizungssteuerung.log.2026-10-19), CSV-Monatsarchive
# (heizungsdaten_2026-09.csv), Entscheidungslog-Generationen (.old.1) und
# Lern-Backups. Ein Upload nur der aktiven Datei liefert davon nichts.
#
# $1 = Datenart (log|csv|jsonl|lern|zyklen)
# $2 = Pfad der aktiven Datei
# $3 = Label (Basisname des Archivs)
# $4... = optionale Suchverzeichnisse (z. B. logs/)
#
# Subshell `( ... )` wie bei upload_file: Der Temp-Trap bleibt lokal.
upload_bestand() (
    art="$1"
    pfad="$2"
    label="$3"
    shift 3
    if ! command -v python3 >/dev/null 2>&1; then
        printf "${RED}✗ Upload des Datenbestands benoetigt python3.${NC}\n"
        exit 1
    fi
    max_bytes="${WPS_UPLOAD_MAX_BYTES:-209715200}"
    # Rohdaten-Budget: so viele Rohdaten duerfen in den Bestand, damit
    # das Archiv sicher unter dem Upload-Limit bleibt. Log- und CSV-Text
    # komprimiert gut (Faktor 8-10), JSON noch besser; der Faktor 4 ist
    # konservativ. Uebersteigt der Bestand das Budget, fallen die
    # AELTESTEN Dateien weg - der juengste Zeitraum bleibt erhalten.
    budget="${WPS_UPLOAD_BUDGET_BYTES:-$((max_bytes * 4))}"
    temp_dir=$(mktemp -d 2>/dev/null) || {
        printf "${RED}✗ Temporaeres Verzeichnis konnte nicht erstellt werden.${NC}\n"
        exit 1
    }
    trap 'rm -rf "$temp_dir"' 0 1 2 3 15
    # Suchverzeichnisse ueber die Umgebung uebergeben: Newline als Trenner
    # erlaubt Leerzeichen im Pfad (z. B. "csv log") ohne Quote-Hackerei.
    suchverz=""
    for _dir in "$@"; do
        suchverz="${suchverz}${_dir}
"
    done
    # stdout (die Archive) in eine Datei, stderr (die Zusammenfassung) in
    # eine Variable: so kann der Manager beides getrennt verwenden.
    #
    # Bau-Phase ankuendigen: Das Komprimieren (deflate Level 9) ueber den
    # ganzen Bestand dauert auf dem Pi Minuten und war bisher vollkommen
    # stumm - von aussen nicht von einem Haenger zu unterscheiden.
    printf "${CYAN}Baue Datenbestand '%s' ... das dauert bei vielen Generationen einige Minuten.${NC}\n" "$art"
    bau_start=$(date +%s)
    info=$(WPS_SUCHVERZ="$suchverz" python3 "$TARGET_DIR/datenbestand.py" \
        --art "$art" --pfad "$pfad" --out-dir "$temp_dir" --label "$label" \
        --max-bytes "$max_bytes" --budget "$budget" \
        2>&1 1>"$temp_dir/archivee.txt")
    bau_dauer=$(( $(date +%s) - bau_start ))
    if [ -z "$info" ] || [ ! -s "$temp_dir/archivee.txt" ]; then
        rm -rf "$temp_dir"
        printf "${RED}✗ Datenbestand konnte nicht zusammengestellt werden (nach %ss).${NC}\n" "$bau_dauer"
        [ -n "$info" ] && printf "${RED}  %s${NC}\n" "$info"
        exit 1
    fi
    printf "${CYAN}Datenbestand: %s (Archiv gebaut in %ss)${NC}\n" "$info" "$bau_dauer"
    # Mehrere Archive (geteilte Uploads): jedes einzeln bestaetigen und
    # hochladen. Jedes Archiv ist fuer sich ein gueltiges ZIP.
    #
    # WICHTIG (Befund v1.18): Die Liste wird ueber FD 3 gelesen, NICHT ueber
    # stdin. Mit `done < datei` erbte `upload_fertig` dieses stdin - die
    # Rueckfrage `read upload_reply` las dann die naechste Zeile der Liste
    # (oder EOF) statt der Nutzereingabe und meldete sofort "Upload
    # abgebrochen", ohne ueberhaupt zu warten. Bei mehreren Archiven fehlte
    # danach zusaetzlich ein Eintrag.
    upload_rc=0
    while IFS= read -r archiv <&3; do
        [ -n "$archiv" ] || continue
        upload_fertig "$archiv" "$label (Datenbestand)" "$(basename "$archiv")"
        [ "$?" -eq 0 ] || { upload_rc=1; break; }
    done 3< "$temp_dir/archivee.txt"
    rm -rf "$temp_dir"
    exit $upload_rc

# Baut EIN Gesamt-Analyse-Paket ueber alle Datenarten (Option 28) - statt
# fuenf Einzel-Uploads. Die Eingabe ist variabel: Zahl = letzte N Tage
# (Default 30 = "letzter Monat"), JJJJ-MM = dieser Kalendermonat. Geschnitten
# wird je Zeile (gesamtpaket.py); ins ZIP kommt nur das Fenster. Das Manifest
# im Paket sagt je Datenart, wie weit die Historie tatsaechlich reicht
# (Log ~14 Tage - ein "Monat Paket" bleibt ehrlich, statt Monat zu behaupten).
# Subshell wie upload_bestand: der Temp-Trap bleibt lokal.
upload_gesamtpaket() (
    pkt_temp_dir=$(mktemp -d 2>/dev/null) || {
        printf "${RED}✗ Temporaeres Verzeichnis konnte nicht erstellt werden.${NC}\n"
        exit 1
    }
    trap 'rm -rf "$pkt_temp_dir"' 0 1 2 3 15
    printf "${CYAN}Zeitraum fuer das Gesamtpaket:${NC}\n"
    printf "  Zahl     = letzte N Tage      (Enter = 30, z. B. 7 fuer eine Woche)\n"
    printf "  JJJJ-MM  = dieser Monat       (z. B. 2026-11)\n"
    printf "Eingabe: "
    IFS= read -r pkt_angabe
    pkt_angabe=$(printf '%s' "${pkt_angabe:-30}" | tr -d ' \t\r')
    case "$pkt_angabe" in
        '' | *[!0-9-]*)
            printf "${RED}'%s' ist weder eine Zahl noch JJJJ-MM - verwende 30 Tage.${NC}\n" "$pkt_angabe"
            pkt_angabe=30
            ;;
        [0-9]*)
            case "$pkt_angabe" in
                *[!0-9]*)
                    # Bindestrich ausserhalb von JJJJ-MM (z. B. "2026-13" faengt
                    # das Muster unten; "30-2" ist Unsinn) -> Default.
                    printf "${RED}'%s' ist keine gueltige Angabe - verwende 30 Tage.${NC}\n" "$pkt_angabe"
                    pkt_angabe=30
                    ;;
            esac
            ;;
    esac
    # JJJJ-MM-Plausibilitaet: Monat 01-12, sonst Default (gesamtpaket faellt
    # bei ungueltigem Monat ebenfalls auf 30 Tage zurueck; hier ehrlich melden).
    case "$pkt_angabe" in
        ????-??)
            pkt_monat=${pkt_angabe#*-}
            case "$pkt_monat" in
                01|02|03|04|05|06|07|08|09|10|11|12) ;;
                *)
                    printf "${RED}Monat '%s' gibt es nicht - verwende 30 Tage.${NC}\n" "$pkt_monat"
                    pkt_angabe=30
                    ;;
            esac
            ;;
    esac
    if [ "$pkt_angabe" -gt 365 ] 2>/dev/null; then
        printf "${YELLOW}%s Tage ist viel - das Fenster wird auf 365 begrenzt.${NC}\n" "$pkt_angabe"
        pkt_angabe=365
    fi
    pkt_label=$(WPS_PKT_ANGABE="$pkt_angabe" python3 -c '
import os
from datetime import date, timedelta
a = os.environ.get("WPS_PKT_ANGABE", "30")
if len(a) == 7 and a[4] == "-":
    print("gesamtanalyse_" + a)
else:
    try:
        n = int(a)
    except ValueError:
        n = 30
    heute = date.today()
    print("gesamtanalyse_%s_bis_%s" % (
        (heute - timedelta(days=n - 1)).isoformat(), heute.isoformat()))
' 2>/dev/null) || pkt_label="gesamtanalyse"
    [ -n "$pkt_label" ] || pkt_label="gesamtanalyse"
    pkt_max_bytes="${WPS_UPLOAD_MAX_BYTES:-209715200}"
    pkt_budget="${WPS_UPLOAD_BUDGET_BYTES:-$((pkt_max_bytes * 4))}"
    printf "${CYAN}Baue Gesamtpaket '%s' (Zeitraum: %s) ... das dauert auf dem Pi einige Minuten.${NC}\n" "$pkt_angabe" "$pkt_label"
    pkt_start=$(date +%s)
    pkt_info=$(WPS_PKT_ANGABE="$pkt_angabe" python3 "$TARGET_DIR/gesamtpaket.py" \
        --angabe "$pkt_angabe" \
        --pfad-log "$LOG_FILE" --pfad-errorlog "$ERROR_LOG_FILE" \
        --pfad-csv "$HEATING_CSV" \
        --pfad-jsonl "$TARGET_DIR/entscheidungs_log.jsonl" \
        --pfad-zyklen "$CYCLE_CSV" --pfad-lern "$LEARNING_JSON" \
        --suchverzeichnis "$REPO_ROOT/logs" \
        --out-dir "$pkt_temp_dir" --label "$pkt_label" \
        --max-bytes "$pkt_max_bytes" --budget "$pkt_budget" \
        2>&1 1>"$pkt_temp_dir/archivee.txt")
    pkt_rc=$?
    pkt_dauer=$(( $(date +%s) - pkt_start ))
    if [ "$pkt_rc" -ne 0 ] || [ -z "$pkt_info" ] || [ ! -s "$pkt_temp_dir/archivee.txt" ]; then
        printf "${RED}✗ Gesamtpaket konnte nicht gebaut werden (nach %ss).${NC}\n" "$pkt_dauer"
        [ -n "$pkt_info" ] && printf "${RED}  %s${NC}\n" "$pkt_info"
        rm -rf "$pkt_temp_dir"
        exit 1
    fi
    printf "${CYAN}Gesamtpaket: %s (gebaut in %ss)${NC}\n" "$pkt_info" "$pkt_dauer"
    pkt_up_rc=0
    while IFS= read -r pkt_archiv <&3; do
        [ -n "$pkt_archiv" ] || continue
        upload_fertig "$pkt_archiv" "Gesamt-Analyse-Paket (Datenbestand)" "$(basename "$pkt_archiv")"
        [ "$?" -eq 0 ] || { pkt_up_rc=1; break; }
    done 3< "$pkt_temp_dir/archivee.txt"
    rm -rf "$pkt_temp_dir"
    exit $pkt_up_rc
)

)

preflight
trap menu_abbruch INT
trap menu_beenden TERM

# SSH-Key sicherstellen, BEVOR der Header den Status anzeigt. Ohne
# laufenden ssh-agent (nach einem Reboot) faellt jeder Deploy mit
# "Permission denied (publickey)" aus. Der Key wird hier einmal geladen -
# die Passphrase fragt ssh-add dabei selbst ab.
if [ -f "$SCRIPT_DIR/ssh_agent.sh" ]; then
    . "$SCRIPT_DIR/ssh_agent.sh"
    sorge_fuer_ssh_agent >/dev/null 2>&1 || true
fi

if [ ! -d "$TARGET_DIR" ]; then
    printf "${RED}Error: $TARGET_DIR not found!${NC}\n"
    exit 1
fi

# Nicht-interaktiver Aufruf: "wps --deploy" fuehrt nur das Deploy aus
# und beendet sich. Damit laesst sich die Anlage von unterwegs aktualisieren:
#     ssh patrik@raspberrypiz2 wps --deploy
# Ohne diesen Weg muesste man sich per SSH einloggen und im Menue blaettern.
case "${1:-}" in
    --deploy)
        printf "${CYAN}=== Deploy (nicht-interaktiv) ===${NC}\n"
        WPS_DEPLOY_NO_RELOAD=1 sh "$SCRIPT_DIR/rpi-deploy.sh"
        deploy_rc=$?
        if [ "$deploy_rc" -eq 0 ]; then
            printf "${GREEN}✓ Deploy abgeschlossen.${NC}\n"
        else
            printf "${RED}✗ Deploy fehlgeschlagen (Exitcode %s).${NC}\n" "$deploy_rc"
        fi
        exit "$deploy_rc"
        ;;
    --*)
        # Unbekanntes Argument: eine Meldung ist besser als ein Menue, das
        # den Fehler stillschweigend ignoriert (so verhielt es sich vorher:
        # "wps --deply" startete einfach das Menue).
        printf "${RED}Unbekanntes Argument: %s${NC}\n" "$1" >&2
        printf "Bekannt: --deploy (nur deployen), --downgrade (letzte gute Kopie)\n" >&2
        printf "Ohne Argument startet das Menue.\n" >&2
        exit 2
        ;;
esac


# Log-Abfrage-Hilfsfunktionen

query_logs_by_time() {
    target="$1"
    maxlines="${2:-50}"
    python3 "$TARGET_DIR/log_query.py" --after "$target" --lines "$maxlines"
    wait_for_key
}

query_logs_by_duration() {
    hours="$1"
    maxlines="${2:-200}"
    if ! is_number "$hours" || [ "$hours" -eq 0 ]; then
        printf "${RED}Ungueltige Stundenzahl: %s${NC}\n" "$hours"
        return 1
    fi
    if ! is_number "$maxlines" || [ "$maxlines" -eq 0 ]; then
        printf "${RED}Ungueltige Zeilenzahl: %s${NC}\n" "$maxlines"
        return 1
    fi
    # Zielverzeichnis und Parameter ueber die Umgebung uebergeben: so kann
    # ein Pfad mit Anfuehrungszeichen den Python-Code nicht zerstoeren.
    WPS_STEER_DIR="$TARGET_DIR" WPS_QUERY_HOURS="$hours" WPS_QUERY_LINES="$maxlines" \
    python3 -c '
import os
import sys
from datetime import datetime, timedelta

ziel = os.environ.get("WPS_STEER_DIR", ".")
sys.path.insert(0, ziel)
stunden = int(os.environ.get("WPS_QUERY_HOURS", "2"))
zeilen = int(os.environ.get("WPS_QUERY_LINES", "200"))

try:
    from log_query import query_logs
except Exception as exc:
    print("log_query nicht verfuegbar: %s" % exc)
    raise SystemExit(1)

grenze = datetime.now().replace(tzinfo=None) - timedelta(hours=stunden)
try:
    ergebnis, _meta = query_logs(after=grenze, lines=zeilen)
except Exception as exc:
    print("Logabfrage fehlgeschlagen: %s" % exc)
    raise SystemExit(1)

for zeile in ergebnis:
    sys.stdout.write(zeile)
if not ergebnis:
    print("Keine Logs in den letzten %d Stunde(n) gefunden." % stunden)
' 2>&1 | zeige
    wait_for_key
}


# Bevorzugt die laufende, direkt bei jedem Kompressorlauf fortgeschriebene
# Historie. Fallback: neueste zyklen.csv aus einem manuellen Analyse-Lauf.
finde_zyklen_csv() {
    if [ -s "$CYCLE_CSV" ] && [ "$(wc -l < "$CYCLE_CSV" 2>/dev/null | tr -d ' ')" -gt 1 ]; then
        printf '%s\n' "$CYCLE_CSV"
        return 0
    fi
    ls -1t "$REPO_ROOT"/logs/analyse_*/zyklen.csv 2>/dev/null | head -n1
}


# Entscheidungs-Log: Pfad und Parameter kommen aus der Umgebung, damit
# Sonderzeichen im Pfad den Python-Code nicht zerstoeren. Zusaetzlich wird
# das API ausgewertet - die KPI-Funktion erwartet Leistung und Strompreis.
show_entcheidungs_log() {
    ENT_LOG_FILE="${WPS_ENT_LOG_FILE:-$TARGET_DIR/entscheidungs_log.jsonl}"
    if [ ! -f "$ENT_LOG_FILE" ]; then
        printf "${RED}entscheidungs_log.jsonl nicht gefunden: %s${NC}\n" "$ENT_LOG_FILE"
        return 1
    fi
    printf "${CYAN}Wie viele Entscheidungen anzeigen? (Default 30):${NC} "
    read -r ent_lines
    ent_lines="${ent_lines:-30}"
    if ! is_number "$ent_lines" || [ "$ent_lines" -eq 0 ]; then
        printf "${RED}Ungueltige Zeilenzahl - verwende Standardwert 30.${NC}\n"
        ent_lines=30
        sleep 1
    fi
    WPS_STEER_DIR="$TARGET_DIR" WPS_ENT_LINES="$ent_lines" python3 -c '
import json
import os
import sys
from pathlib import Path

ziel = os.environ.get("WPS_STEER_DIR", ".")
sys.path.insert(0, ziel)
zeilen = int(os.environ.get("WPS_ENT_LINES", "30"))

try:
    import entscheidungs_log as el
except Exception as exc:
    print("entscheidungs_log nicht ladbar: %s" % exc)
    raise SystemExit(1)

try:
    # 8 Tage (192 h): die Detailansicht soll etwa die letzte Woche zeigen,
    # nicht nur die letzten drei Tage.
    # `historie_voll`: die Anzeige braucht PV/Ueberschuss/Haus/SOC/t_unten -
    # `historie` reduziert auf die Felder des Dienstes (OOM-Schutz) und lieferte
    # deshalb "PV=- | SOC=None | unten=NoneC" (Befund 31.10.2026).
    leser = getattr(el, "historie_voll", None) or el.historie
    eintraege = leser(192, limit=zeilen)
except Exception as exc:
    print("Historie nicht lesbar: %s" % exc)
    raise SystemExit(1)

print("Letzte %d Entscheidungen (8 Tage):" % len(eintraege))
print("-" * 78)
for e in eintraege:
    laeuft = "EIN" if e.get("kompressor_laeuft") else "AUS"
    soll = "EIN" if e.get("soll_einschalten") else "AUS"
    f = e.get("feedin_w")
    f_txt = ("%.0fW" % f) if isinstance(f, (int, float)) else "-"
    # PV-Erzeugung getrennt von der Einspeisung: die Quellenpruefung der
    # Regelung arbeitet mit der Erzeugung, nicht mit dem Export ins Netz.
    p = e.get("pv_acpower_w")
    p_txt = ("%.0fW" % p) if isinstance(p, (int, float)) else "-"
    # Aus der Wechselrichterbilanz abgeleitet: Hausverbrauch und der fuer die
    # WP verbleibende PV-Ueberschuss (energy_source.hausverbrauch_watt).
    hb = e.get("hausverbrauch_w")
    hb_txt = ("%.0fW" % hb) if isinstance(hb, (int, float)) else "-"
    ub = e.get("pv_ueberschuss_w")
    ub_txt = ("%.0fW" % ub) if isinstance(ub, (int, float)) else "-"
    # Override sichtbar machen (A2): weicht die Handlung von der Regel-
    # Empfehlung ab (Mindestlaufzeit/-pause, Debounce, Sicherheit), nennt
    # handlung_override den Grund. Ohne diesen Hinweis liest sich
    # "soll=EIN | WP=AUS" neben einem "-> EIN"-Grund wie ein Fehler.
    ov = e.get("handlung_override")
    grund_txt = str(e.get("grund", ""))
    if ov:
        grund_txt = "[Override] %s | %s" % (ov, grund_txt)
    # Start-Sperre sichtbar machen (Befund 31.10.2026): "soll=EIN | WP=AUS"
    # hatte keinen erkennbaren Grund - die Sperre steht in
    # diagnostics.blocking_code/blocking_reason (Mindestpause, Sensor,
    # Verdampfer, Boiler-Max ...). Ohne diese Angabe muss man im Log suchen.
    diag = e.get("diagnostics") if isinstance(e.get("diagnostics"), dict) else {}
    block = e.get("blocking_code") or diag.get("blocking_code")
    block_txt = ""
    if block:
        block_grund = str(diag.get("blocking_reason") or "")[:70]
        block_txt = " | Block: %s%s" % (
            block, (" (%s)" % block_grund) if block_grund else "")
    print("%s | %s | soll=%s | WP=%s | PV=%s | Ueber=%s | Haus=%s | einsp=%s | SOC=%s | unten=%sC | %s%s" % (
        e.get("ts", "?"), e.get("gewinner", "-"), soll, laeuft, p_txt, ub_txt, hb_txt, f_txt,
        e.get("soc"), e.get("t_unten"), grund_txt[:140], block_txt))
print("-" * 78)

# Die KPI-Funktion benoetigt WP-Leistung und Strompreis als Pflichtargumente.
leistung, preis = 600.0, 0.35
try:
    daten = json.loads((Path(ziel) / "wp_steuerung_parameter.json").read_text(encoding="utf-8"))
    leistung = float(daten.get("wp", {}).get("leistung_watt", leistung))
    preis = float(daten.get("kpi", {}).get("strompreis_eur_kwh", preis))
except Exception:
    pass

try:
    k = el.kpis(leistung, preis)
    print("KPIs heute:    %s" % k.get("heute"))
    print("KPIs 7 Tage:  %s" % k.get("sieben_tage"))
except TypeError as exc:
    print("KPI-Aufruf inkompatibel: %s" % exc)
except Exception as exc:
    print("KPI-Abfrage fehlgeschlagen: %s" % exc)
' 2>&1 | zeige
    wait_for_key
}

# Health-Endpunkt der laufenden Steuerung abfragen.
show_control_health() {
    printf "${CYAN}=== Steuerungs-Health (API) ===${NC}\n"
    printf "API-Basis: %s\n" "${WPS_API_BASE:-http://127.0.0.1:8000}"
    if [ -n "$(api_key_read)" ]; then
        printf "API-Key:    gesetzt\n"
    else
        printf "${YELLOW}API-Key:    nicht gesetzt (WPS_API_KEY) - Schreibzugriffe sind deaktiviert.${NC}\n"
        printf "             Erzeugen: Option 24.\n"
    fi
    if python3 "$SCRIPT_DIR/manager_health.py" health; then
        :
    else
        rc=$?
        if [ "$rc" -eq 2 ]; then
            printf "${YELLOW}Hinweis: Status ist nicht 'ok' (siehe oben).${NC}\n"
        else
            printf "${RED}Health-Abfrage nicht moeglich.${NC}\n"
            printf "Laeuft der Dienst? Pruefe Option 13 und den API-Port.\n"
        fi
    fi
    wait_for_key
}

# Analyse-Qualitaetsbericht anzeigen.
show_analysis_quality() {
    REPORT="${WPS_QUALITY_REPORT:-}"
    if [ -z "$REPORT" ]; then
        REPORT=$(finde_qualitaets_report)
    fi
    if [ -z "$REPORT" ]; then
        printf "${YELLOW}Kein quality_report.json gefunden.${NC}\n"
        printf "Der Bericht entsteht nach einem Analyse-Lauf (Option 20.2).\n"
        return 1
    fi
    printf "${CYAN}Bericht: %s${NC}\n" "$REPORT"
    WPS_QUALITY_REPORT="$REPORT" python3 "$SCRIPT_DIR/manager_health.py" quality
    rc=$?
    if [ "$rc" -eq 2 ]; then
        printf "${YELLOW}Hinweis: Qualitaetsstufe ist nicht gruen (siehe Probleme oben).${NC}\n"
    elif [ "$rc" -ne 0 ]; then
        printf "${RED}Qualitaetsbericht nicht lesbar.${NC}\n"
    fi
    # BEFUND 31.10.2026: Nach einem Update der Auswertungslogik zeigte
    # Option 23 weiter den ALTEN Bericht (rev 67adf23) - die Probleme kamen
    # aus dem alten Erzeuger. Ist die Revision im Bericht eine andere als die
    # des Repos, wird das gesagt und der Neulauf direkt angeboten.
    bericht_rev=$(python3 -c "import json,sys;d=json.load(open(sys.argv[1],encoding='utf-8-sig'));print(d.get('git_revision') or '')" "$REPORT" 2>/dev/null || true)
    repo_rev=$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || true)
    if [ -n "$bericht_rev" ] && [ -n "$repo_rev" ] && [ "$bericht_rev" != "$repo_rev" ]; then
        printf "\n${YELLOW}Der Bericht stammt von Revision %s, das Repo steht auf %s.${NC}\n" \
            "$bericht_rev" "$repo_rev"
        printf "Die Auswertung ist damit aelter als der Code. Analyse jetzt neu erzeugen? (j/N): "
        read -r neu_lauf
        case "$neu_lauf" in
            [Jj]*) run_auto_analysis ;;
        esac
    fi
    wait_for_key
}

# --- API-Schluessel ------------------------------------------------------------
# Warum ueberhaupt: api.py liest WPS_API_KEY EINMAL beim Import (Zeile 66).
# Steht dort nichts, ist API_KEY leer, und _check_api_key beantwortet
# jede Schreibroute mit 503 - auch /control, also auch den Not-Aus.
# Diese Datei zu setzen war bisher nur von Hand moeglich.
#
# WICHTIG fuer jede Aenderung: der Dienst muss neu gestartet werden.
# Eine geaenderte api.env wirkt erst nach dem Neustart.
API_ENV_FILE="${WPS_API_ENV_FILE:-/etc/wpssteuerung/api.env}"
API_ENV_DIR="${API_ENV_FILE%/*}"
API_API_BASE="${WPS_API_BASE:-http://127.0.0.1:8000}"
# Gruppe des aufrufenden Benutzers. Die Datei gehoert root, aber sie muss
# fuer den Betreiber lesbar sein - er soll den Schluessel ja in der App
# eintragen koennen. Deshalb root:<eigene-gruppe> 640 und nicht root:root.
API_GRUPPE="${WPS_API_GROUP:-$(id -gn 2>/dev/null || echo root)}"

# Schluessel aus der Datei lesen (nur den Wert, ohne Prefix).
api_key_read() {
    [ -r "$API_ENV_FILE" ] || return 1
    sed -n 's/^WPS_API_KEY=//p' "$API_ENV_FILE" 2>/dev/null | head -n 1
}

# Prueft gegen die LAUFENDE API, ob der Schluessel dort ankommt.
# Bewusst eine harmlose, nur lesende Route mit Key-Pflicht
# (/config/export, in api.py per _check_api_key geschuetzt):
#   200 = angenommen    401 = passt nicht (Dienst nicht neu gestartet)
#   503 = im Dienst gar kein Schluessel hinterlegt
# Eine /control-Probe waere naheliegend, wuerde aber beim ersten
# erfolgreichen Test einen Not-Aus ausloesen.
api_key_probe() {
    key="$1"
    if [ -z "$key" ]; then
        printf "${YELLOW}Kein Schluessel in %s.${NC}\n" "$API_ENV_FILE"
        return 0
    fi
    if ! command -v curl >/dev/null 2>&1; then
        printf "${YELLOW}curl fehlt - Probe nicht moeglich.${NC}\n"
        return 0
    fi
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
        -H "X-API-Key: $key" "$API_API_BASE/config/export" 2>/dev/null)
    # 000 heisst "keine Verbindung". Nach einem Neustart ist das oft nur
    # noch der Moment bis uvicorn den Port bindet - verify_service_action
    # sieht dagegen schon "active", weil der Prozess laeuft. Deshalb hier
    # nachfassen, statt dem Nutzer einen Fehler zu zeigen, der in ein paar
    # Sekunden von selbst verschwaende.
    versuch=0
    while [ "$code" = "000" ] && [ "$versuch" -lt 10 ]; do
        sleep 2
        versuch=$((versuch + 1))
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 \
            -H "X-API-Key: $key" "$API_API_BASE/config/export" 2>/dev/null)
    done
    case "$code" in
        200) printf "${GREEN}✓ Laufender Dienst akzeptiert den Schluessel.${NC}\n" ;;
        401) printf "${RED}✗ Dienst lehnt den Schluessel ab (401).${NC}\n"
             printf "  Meist fehlt der Neustart: api.py liest nur beim Start.\n" ;;
        503) printf "${RED}✗ Dienst hat keinen Schluessel (503).${NC}\n"
             printf "  Die Datei stimmt, wird aber nicht geladen.\n" ;;
        000) printf "${YELLOW}✗ Keine Antwort von %s nach 20 s.${NC}\n" "$API_API_BASE"
             printf "  Laeuft der Dienst?      systemctl is-active wpsteuerung\n"
             printf "  Laeuft der API-Port?    ss -tlnp | grep 8000\n"
             printf "  Journal:                journalctl -u wpsteuerung -n 30 --no-pager\n" ;;
        *)   printf "${YELLOW}✗ Unerwartete Antwort: HTTP %s${NC}\n" "$code" ;;
    esac
}

api_key_status() {
    printf "${CYAN}=== API-Schluessel ===${NC}\n"
    printf "Datei:        %s\n" "$API_ENV_FILE"
    printf "API-Basis:    %s\n" "$API_API_BASE"
    echo ""
    key=$(api_key_read)
    if [ -n "$key" ]; then
        printf "${GREEN}Status: gesetzt (%s Zeichen).${NC}\n" "${#key}"
    elif [ -f "$API_ENV_FILE" ]; then
        # Die Datei ist da, der Benutzer darf sie aber nicht lesen. Das ist
        # kein "nicht gesetzt" - es ist die Rechtevergabe. Genau hier ist
        # es auf dem Pi gescheitert: root:root 640 ist fuer root lesbar,
        # aber nicht fuer den Benutzer, der den Schluessel eintragen soll.
        printf "${RED}Status: Datei vorhanden, aber fuer dich nicht lesbar.${NC}\n"
        printf "  Datei : %s\n" "$API_ENV_FILE"
        printf "  Rechte: %s\n" "$(ls -l "$API_ENV_FILE" 2>/dev/null | cut -c1-10)"
        printf "  Du   : %s (Gruppe %s)\n" "$(id -un)" "$(id -gn)"
        printf "\n  Das Menue laeuft als normaler Benutzer, systemd liest die\n"
        printf "  Datei als root. Damit beides geht, muss die Datei der eigenen\n"
        printf "  Gruppe gehoeren:\n"
        printf "    sudo chown root:%s %s\n" "$API_GRUPPE" "$API_ENV_FILE"
        printf "    sudo chgrp %s %s\n" "$API_GRUPPE" "$API_ENV_DIR"
    else
        printf "${YELLOW}Status: NICHT gesetzt (keine Datei).${NC}\n"
        printf "  Folge: /control, /command, /config, /config/export,\n"
        printf "         /debug/csv und /history/regeln antworten mit 503.\n"
        printf "  Telegram funktioniert trotzdem - der Handler umgeht die API.\n"
        printf "  Abhilfe: hier 'Neuen Schluessel erzeugen'.\n"
    fi
    echo ""
    # Querverweis: eine vorhandene api.env hilft nur, wenn die Unit sie
    # auch liest. Genau daran ist es auf dem Pi gescheitert.
    if ! unit_aktiv_hat 'EnvironmentFile'; then
        printf "${RED}✗ Die installierte Unit hat KEINE EnvironmentFile-Zeile.${NC}\n"
        printf "  Selbst ein gesetzter Schluessel wird dann nie gelesen.\n"
        printf "  Abhilfe: Option 25 (Unit installieren / aktualisieren).\n"
        echo ""
    fi
    printf "Laufender Dienst:\n"
    api_key_probe "$key"
    echo ""
    printf "In der App:     Dashboard -> Karte 'Verbindung'\n"
    printf "In der WebApp:  localStorage.setItem('wp_api_key', '<key>')\n"
}

# Erzeugt einen neuen Schluessel. Einen bestehenden ersetzt das nur nach
# Rueckfrage und legt den alten zurueck - ein versehentlich
# ueberschriebener Schluessel waere sonst nicht wiederherstellbar.
api_key_erzeugen() {
    key=$(python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null)
    if [ -z "$key" ]; then
        printf "${RED}✗ Konnte keinen Schluessel erzeugen (python3/secrets).${NC}\n"
        return 1
    fi

    alt=$(api_key_read)
    if [ -n "$alt" ]; then
        printf "${YELLOW}Es ist bereits ein Schluessel gesetzt.${NC}\n"
        printf "Ein neuer Schluessel macht WebApp und Android-App sofort\n"
        printf "unbrauchbar, bis dort der neue eingetragen ist.\n"
        printf "Neuen Schluessel erzeugen? [j/N] "
        read -r antwort
        case "$antwort" in
            j|J|y|Y) ;;
            *) printf "Abgebrochen.\n"; return 0 ;;
        esac
        sudo cp -p "$API_ENV_FILE" "$API_ENV_FILE.bak" 2>/dev/null \
            && printf "Alter Schluessel gesichert: %s.bak\n" "$API_ENV_FILE"
    fi

    printf "Ziel: %s\n" "$API_ENV_FILE"
    # Verzeichnis: 750 root:<gruppe> - "x" ist noetig, sonst findet der
    # Benutzer die Datei gar nicht erst.
    if ! sudo install -d -m 750 -o root -g "$API_GRUPPE" "$API_ENV_DIR"; then
        printf "${RED}✗ Verzeichnis %s nicht anlegbar.${NC}\n" "$API_ENV_DIR"
        return 1
    fi

    # Atomar: erst in eine temporaere Datei im selben Verzeichnis, dann
    # umbenennen. Ein abgebrochener Schreibvorgang hinterlaesst so weder
    # eine leere noch eine halbe api.env.
    #
    # Vorhandene WPS_TRUST_PROXY-Zeile uebernehmen: die Datei enthaelt neben
    # dem Key auch die Proxy-Netze (Rate-Limit, siehe api.py). Ein Schluessel-
    # Wechsel darf sie nicht stillschweigend loeschen - sonst faellt das
    # Rate-Limit hinter dem Tunnel auf die gemeinsame Tunnel-IP zurueck.
    trust_zeile=""
    if [ -f "$API_ENV_FILE" ] && sudo test -r "$API_ENV_FILE"; then
        trust_zeile=$(sudo grep -E '^WPS_TRUST_PROXY=' "$API_ENV_FILE" 2>/dev/null | tail -n 1)
    fi
    tmp=$(sudo mktemp "$API_ENV_DIR/.api.env.XXXXXX") || {
        printf "${RED}✗ Temporaere Datei nicht anlegbar.${NC}\n"; return 1; }
    {
        printf 'WPS_API_KEY=%s\n' "$key"
        if [ -n "$trust_zeile" ]; then
            printf '%s\n' "$trust_zeile"
            printf "Bestehende WPS_TRUST_PROXY-Zeile uebernommen.\n"
        fi
    } | sudo tee "$tmp" >/dev/null 2>&1
    sudo chmod 640 "$tmp" || true
    sudo chown "root:$API_GRUPPE" "$tmp" 2>/dev/null || true
    if ! sudo mv "$tmp" "$API_ENV_FILE"; then
        sudo rm -f "$tmp" 2>/dev/null || true
        printf "${RED}✗ Datei konnte nicht ersetzt werden.${NC}\n"
        return 1
    fi
    printf "${GREEN}✓ %s geschrieben (640, root:%s).${NC}\n" "$API_ENV_FILE" "$API_GRUPPE"

    printf "\nNeustart noetig - die Datei wird nur beim Dienststart gelesen.\n"
    printf "Jetzt neu starten? [j/N] "
    read -r antwort
    case "$antwort" in
        j|J|y|Y) verify_service_action restart wpsteuerung && header_verwerfen ;;
        *) printf "Dienst nicht neu gestartet. Der Schluessel wirkt erst\n"
           printf "nach 'systemctl restart wpsteuerung'.\n" ;;
    esac
    api_key_probe "$key"
}

api_key_anzeigen() {
    key=$(api_key_read)
    if [ -z "$key" ]; then
        if [ -f "$API_ENV_FILE" ]; then
            printf "${RED}Die Datei %s existiert, ist aber nicht lesbar.${NC}\n" "$API_ENV_FILE"
            printf "Rechte: %s\n" "$(ls -l "$API_ENV_FILE" 2>/dev/null | cut -c1-10)"
            printf "Abhilfe:\n"
            printf "  sudo chown root:%s %s\n" "$API_GRUPPE" "$API_ENV_FILE"
            printf "  sudo chgrp %s %s\n" "$API_GRUPPE" "$API_ENV_DIR"
            return 1
        fi
        printf "${YELLOW}Kein Schluessel gesetzt (keine Datei).${NC}\n"
        printf "Erzeugen: Option 2 in diesem Menue.\n"
        return 1
    fi
    printf "Schluessel (fuer WebApp und Android-App):\n\n"
    printf "  %s\n\n" "$key"
    printf "Nur fuer die eigene Anmeldung - nicht weitergeben.\n"
    if [ -f "$API_ENV_FILE.bak" ]; then
        printf "Vorheriger Schluessel: %s.bak\n" "$API_ENV_FILE"
    fi
}

# Entfernt den Schluessel wieder. Das ist der dokumentierte Rueckweg in
# den gesperrten Zustand: danach antworten alle Schreibrouten mit 503,
# die Heizung laeuft aber weiter.
api_key_entfernen() {
    if [ ! -f "$API_ENV_FILE" ]; then
        printf "${YELLOW}Es existiert keine %s.${NC}\n" "$API_ENV_FILE"
        return 0
    fi
    printf "Damit faellt der Schreibschutz wieder auf 503 zurueck.\n"
    printf "WebApp und Android-App koennen danach nichts mehr schreiben,\n"
    printf "Telegram weiterhin schon. Die Heizung laeuft normal.\n"
    printf "Wirklich entfernen? [j/N] "
    read -r antwort
    case "$antwort" in
        j|J|y|Y) ;;
        *) printf "Abgebrochen.\n"; return 0 ;;
    esac
    if sudo rm -f "$API_ENV_FILE" "$API_ENV_FILE.bak"; then
        printf "${GREEN}✓ Entfernt.${NC}\n"
    else
        printf "${RED}✗ Datei konnte nicht entfernt werden.${NC}\n"
        return 1
    fi
    printf "Neustart noetig, damit der Dienst den Schluessel vergisst.\n"
    printf "Jetzt neu starten? [j/N] "
    read -r antwort
    case "$antwort" in
        j|J|y|Y) verify_service_action restart wpsteuerung && header_verwerfen ;;
        *) printf "Dienst nicht neu gestartet.\n" ;;
    esac
}

api_key_menu() {
    while :; do
        clear
        printf "${BLUE}=========================================================${NC}\n"
        printf "               API-Schluessel (Schreibschutz)\n"
        printf "${BLUE}=========================================================${NC}\n"
        api_key_status
        printf "${BLUE}---------------------------------------------------------${NC}\n"
        printf "1) Status und Pruefung gegen den laufenden Dienst\n"
        printf "2) Neuen Schluessel erzeugen (bestaehenden ersetzen)\n"
        printf "3) Schluessel anzeigen\n"
        printf "4) Schluessel entfernen (Schreibzugriff wieder sperren)\n"
        printf "0) Zurueck zum Hauptmenue\n"
        printf "Choice: "
        read -r api_choice
        case "$api_choice" in
            1) api_key_status ;;
            2) api_key_erzeugen ;;
            3) api_key_anzeigen ;;
            4) api_key_entfernen ;;
            0) return 0 ;;
            *) printf "${RED}Ungueltige Auswahl: %s${NC}\n" "$api_choice" ;;
        esac
        wait_for_key
    done
}

# --- Steuerungs-Unit ---------------------------------------------------------
# Anlass: die Unit aus Steuerung/wpsteuerung.service wird von KEINEM Skript
# installiert - die Doku sagt "selbst anlegen". Dadurch lief auf dem Pi eine
# handgebaute, aeltere Unit. Der Effekt war doppelt:
#   * ohne EnvironmentFile=-/etc/wpssteuerung/api.env wird WPS_API_KEY nie
#     gelesen (alle Schreibrouten 503),
#   * ohne RestartPreventExitStatus=42 startet systemd nach einem Not-Aus den
#     Dienst nach 10 Sekunden wieder (Restart=always).
# wp-analyse.service wird dagegen sehr wohl installiert (install_auto_analysis),
# genau nach dem Muster unten.
UNIT_QUELLE="$REPO_ROOT/Steuerung/wpsteuerung.service"
UNIT_ZIEL="/etc/systemd/system/wpsteuerung.service"

# Prueft die INSTALLIERTE Unit (nicht die im Repo) auf eine Zeile.
unit_aktiv_hat() {
    systemctl cat wpsteuerung 2>/dev/null | grep -qi "$1"
}

stuerung_unit_status() {
    printf "${CYAN}=== Installierte Unit ===${NC}\n"
    printf "Quelle im Repo: %s\n" "$UNIT_QUELLE"
    printf "Installiert:    %s\n" "$UNIT_ZIEL"
    echo ""
    if [ ! -f "$UNIT_ZIEL" ]; then
        printf "${RED}✗ Keine Unit installiert.${NC}\n"
        printf "  Abhilfe: hier 'Unit installieren / aktualisieren'.\n"
        return 1
    fi
    if unit_aktiv_hat 'EnvironmentFile'; then
        printf "${GREEN}✓ EnvironmentFile vorhanden - WPS_API_KEY wird gelesen${NC}\n"
    else
        printf "${RED}✗ KEINE EnvironmentFile-Zeile - WPS_API_KEY wird ignoriert${NC}\n"
        printf "  Folge: /control und alle anderen Schreibrouten antworten 503.\n"
    fi
    if unit_aktiv_hat 'RestartPreventExitStatus=42'; then
        printf "${GREEN}✓ RestartPreventExitStatus=42 - der Not-Aus bleibt stehen${NC}\n"
    else
        printf "${RED}✗ KEIN RestartPreventExitStatus=42 - systemd startet den${NC}\n"
        printf "  Dienst nach einem Not-Aus nach 10 s wieder. Die Sperrdatei${NC}\n"
        printf "  verhindert weiter das Heizen, der Dienst laeuft aber trotzdem.\n"
    fi
    if unit_aktiv_hat 'StartLimitIntervalSec=0'; then
        printf "${GREEN}✓ StartLimit deaktiviert - kein Ausfall nach Fehlstarts${NC}\n"
    else
        printf "${YELLOW}! StartLimit nicht deaktiviert - nach 5 Fehlstarts bleibt${NC}\n"
        printf "  der Dienst aus. Das hat am 15.09. zu einer Luecke gefuehrt.\n"
    fi
    echo ""
    if [ -f "$UNIT_QUELLE" ]; then
        if cmp -s "$UNIT_QUELLE" "$UNIT_ZIEL"; then
            printf "Stand: identisch mit dem Repo.\n"
        else
            printf "${YELLOW}Stand: WEICHT vom Repo ab.${NC}\n"
        fi
    fi
    if [ -f "$UNIT_ZIEL.bak" ]; then
        printf "Sicherung der vorherigen Unit: %s.bak\n" "$UNIT_ZIEL"
    fi
}

stuerung_unit_installieren() {
    if [ ! -f "$UNIT_QUELLE" ]; then
        printf "${RED}✗ Quelldatei fehlt: %s${NC}\n" "$UNIT_QUELLE"
        printf "  Bitte zuerst den aktuellen Code deployen (Option 4).\n"
        return 1
    fi
    printf "${CYAN}Installiere Unit aus dem Repo ...${NC}\n"
    printf "  %s\n  -> %s\n" "$UNIT_QUELLE" "$UNIT_ZIEL"

    if [ -f "$UNIT_ZIEL" ] && ! cmp -s "$UNIT_QUELLE" "$UNIT_ZIEL"; then
        echo ""
        printf "${YELLOW}Die installierte Unit weicht ab.${NC}\n"
        diff -u "$UNIT_ZIEL" "$UNIT_QUELLE" 2>/dev/null | head -n 30 || true
        echo ""
        printf "Bestehende Unit als .bak sichern und ersetzen? [j/N] "
        read -r antwort
        case "$antwort" in
            j|J|y|Y) ;;
            *) printf "Abgebrochen.\n"; return 0 ;;
        esac
        sudo cp -p "$UNIT_ZIEL" "$UNIT_ZIEL.bak" \
            && printf "Gesichert: %s.bak\n" "$UNIT_ZIEL"
    fi

    sudo install -m 0644 "$UNIT_QUELLE" "$UNIT_ZIEL" || {
        printf "${RED}✗ install fehlgeschlagen.${NC}\n"; return 1; }
    sudo systemctl daemon-reload || {
        printf "${RED}✗ daemon-reload fehlgeschlagen.${NC}\n"; return 1; }
    printf "${GREEN}✓ Unit installiert, daemon-reload ausgefuehrt.${NC}\n"

    printf "\nNeustart noetig, damit die neue Unit und api.env wirken.\n"
    printf "Jetzt neu starten? [j/N] "
    read -r antwort
    case "$antwort" in
        j|J|y|Y) verify_service_action restart wpsteuerung && header_verwerfen ;;
        *) printf "Nicht neu gestartet - die Aenderung wirkt erst dann.\n"
           printf "  systemctl restart wpsteuerung\n"; return 0 ;;
    esac
    echo ""
    stuerung_unit_status
    api_key_probe "$(api_key_read)"
}

# ---------------------------------------------------------------------------
# Entwicklungswerkzeuge aus dem venv entfernen (Option 26)
#
# Hintergrund: requirements.txt enthaelt seit 11.2026 nur noch die Laufzeit,
# die Werkzeuge stehen in requirements-dev.txt. Ein `pip install -r
# requirements-pi.txt` auf einem BESTEHENDEN Pi entfernt aber nichts - die
# Werkzeuge aus der Zeit davor bleiben installiert. Auf einem 512-MB-Geraet
# ist das Grundlast (ruff/mypy/pytest), ohne im Betrieb je verwendet zu
# werden. Diese Option macht das gezielt und nach Rueckfrage rueckgaengig.
#
# Das venv wird aus der laufenden Installation abgeleitet:
#   $WPS_VENV  ->  <repo>/.venv  ->  python3 -m venv
# Der Dienst laeuft mit <venv>/bin/python (siehe wpsteuerung.service).
venv_python() {
    if [ -n "$WPS_VENV_PYTHON" ] && [ -x "$WPS_VENV_PYTHON" ]; then
        printf '%s\n' "$WPS_VENV_PYTHON"
        return 0
    fi
    for kandidat in "$REPO_ROOT/.venv/bin/python" "$REPO_ROOT/venv/bin/python"; do
        if [ -x "$kandidat" ]; then
            printf '%s\n' "$kandidat"
            return 0
        fi
    done
    return 1
}

# Namen der Werkzeuge, die nicht auf den Pi gehoeren. Bewusst nur diese:
# pytest-asyncio bringt pytest mit, wird aber separat gefuehrt, damit die
# Ausgabe vollstaendig ist. "mock" ist nicht dabei - das Repo nutzt
# unittest.mock aus der Standardbibliothek.
DEV_WERKZEUGE="pytest pytest-asyncio ruff mypy"

dev_werkzeuge_status() {
    printf "${CYAN}=== Entwicklungswerkzeuge ===${NC}\n"
    vpy=$(venv_python) || {
        printf "${YELLOW}Kein venv gefunden.${NC}\n"
        printf "  Erwartet: %s\n" "$REPO_ROOT/.venv/bin/python"
        printf "  Oder WPS_VENV_PYTHON auf den Interpreter setzen.\n"
        return 1
    }
    printf "Interpreter:  %s\n" "$vpy"
    printf "Installiert:  %s\n\n" "$DEV_WERKZEUGE"

    gefunden=0
    for paket in $DEV_WERKZEUGE; do
        version=$("$vpy" -c "import importlib.metadata as m
try:
    print(m.version('$paket'))
except Exception:
    pass" 2>/dev/null)
        if [ -n "$version" ]; then
            printf "  ${YELLOW}%-16s %s${NC}\n" "$paket" "$version"
            gefunden=$((gefunden + 1))
        fi
    done

    if [ "$gefunden" -eq 0 ]; then
        printf "${GREEN}✓ Keine Entwicklungswerkzeuge installiert.${NC}\n"
        return 0
    fi
    printf "\n${DIM}Sie werden im Betrieb nicht benoetigt (nur Entwicklung/CI).${NC}\n"
    printf "${DIM}Laufzeit-Pakete bleiben unberuehrt.${NC}\n"
    return 0
}

dev_werkzeuge_entfernen() {
    vpy=$(venv_python) || {
        printf "${RED}✗ Kein venv gefunden - Abbruch.${NC}\n"
        printf "  Erwartet: %s\n" "$REPO_ROOT/.venv/bin/python"
        return 1
    }
    printf "${CYAN}=== Entwicklungswerkzeuge entfernen ===${NC}\n"
    printf "Interpreter: %s\n\n" "$vpy"
    # Erst zeigen, was da ist - die Statusanzeige ist die gemeinsame Basis
    # beider Wege (Status && Entfernen).
    dev_werkzeuge_status
    printf "\n"

    # Was ist ueberhaupt da? Ohne Treffer ist die Option gegenstandslos.
    installiert=""
    for paket in $DEV_WERKZEUGE; do
        if "$vpy" -c "import importlib.metadata as m
try:
    m.version('$paket')
except Exception:
    raise SystemExit(1)" 2>/dev/null; then
            installiert="$installiert $paket"
        fi
    done
    if [ -z "$installiert" ]; then
        printf "${GREEN}✓ Nichts zu tun - keine der Werkzeuge ist installiert.${NC}\n"
        return 0
    fi

    printf "Folgende Pakete werden entfernt:%s\n" "$installiert"
    printf "${YELLOW} Laufzeit-Pakete (fastapi, aiohttp, pandas, ...) bleiben.${NC}\n"
    printf "\nWirklich entfernen? [j/N] "
    read -r antwort
    case "$antwort" in
        j|J|y|Y) ;;
        *) printf "Abgebrochen.\n"; return 0 ;;
    esac

    # Kein --yes: pip soll bei Abhaengigkeitskonflikten lieber abbrechen,
    # als still etwas mitzunehmen, das die Laufzeit braucht.
    if ! "$vpy" -m pip uninstall -y $installiert; then
        printf "${RED}✗ pip uninstall ist fehlgeschlagen.${NC}\n"
        printf "  Nichts wurde veraendert, der Dienst laeuft weiter.\n"
        return 1
    fi
    printf "${GREEN}✓ Entwicklungswerkzeuge entfernt.${NC}\n"
    printf "\n${DIM}Ein Dienst-Neustart ist nicht noetig - die Laufzeit ist nicht${NC}\n"
    printf "${DIM}betroffen. Pruefen: %s\n" "$REPO_ROOT/.venv/bin/python -c 'import fastapi'"
    return 0
}

# Neuesten Qualitaetsbericht suchen (Analyse-Ordner, dann Projektwurzel).
finde_qualitaets_report() {
    for basis in "$REPO_ROOT/logs" "$TARGET_DIR/logs" "$REPO_ROOT"; do
        [ -d "$basis" ] || continue
        treffer=$(find "$basis" -name 'quality_report.json' -type f 2>/dev/null | head -n 1)
        if [ -n "$treffer" ]; then
            printf '%s\n' "$treffer"
            return 0
        fi
    done
    return 1
}

wait_for_key() {
    printf "\n${YELLOW}Drücke Enter, um ins Menü zurückzukehren...${NC}"
    # Strg+C wird auch hier abgefangen und fuehrt zurueck ins Menue
    # (menu_abbruch beendet den Prozess nicht mehr).
    read -r dummy
    return 0
}

analysis_status() {
    timer_enabled=$(systemctl is-enabled wp-analyse.timer 2>/dev/null || true)
    timer_active=$(systemctl is-active wp-analyse.timer 2>/dev/null || true)
    [ -n "$timer_enabled" ] || timer_enabled=unbekannt
    [ -n "$timer_active" ] || timer_active=inaktiv
    printf "${CYAN}=== Automatische Analyse ===${NC}\n"
    printf "Timer enabled: %s\n" "$timer_enabled"
    printf "Timer active:  %s\n" "$timer_active"
    printf "Service:       %s\n" "$(systemctl show wp-analyse.service -p LoadState --value 2>/dev/null || echo unbekannt)"
    printf "Letztes Resultat: %s (ExecMainStatus %s)\n" \
        "$(systemctl show wp-analyse.service -p Result --value 2>/dev/null || echo n/a)" \
        "$(systemctl show wp-analyse.service -p ExecMainStatus --value 2>/dev/null || echo n/a)"
    systemctl list-timers wp-analyse.timer --all --no-pager 2>/dev/null || true
}

install_auto_analysis() {
    service_unit="$REPO_ROOT/Steuerung/wp-analyse.service"
    timer_unit="$REPO_ROOT/Steuerung/wp-analyse.timer"
    if [ ! -f "$service_unit" ] || [ ! -f "$timer_unit" ]; then
        printf "${RED}Timer-Dateien fehlen. Bitte zuerst den aktuellen Code deployen.${NC}\n"
        return 1
    fi
    printf "${CYAN}Installiere und aktiviere taegliche WP-Analyse ...${NC}\n"
    sudo install -m 0644 "$service_unit" /etc/systemd/system/wp-analyse.service || return 1
    sudo install -m 0644 "$timer_unit" /etc/systemd/system/wp-analyse.timer || return 1
    sudo systemctl daemon-reload || return 1
    sudo systemctl enable --now wp-analyse.timer || return 1
    if systemctl is-enabled --quiet wp-analyse.timer && systemctl is-active --quiet wp-analyse.timer; then
        printf "${GREEN}✓ wp-analyse.timer installiert, aktiviert und aktiv.${NC}\n"
        systemctl list-timers wp-analyse.timer --all --no-pager 2>/dev/null || true
        return 0
    fi
    printf "${RED}✗ Timer ist nach der Installation nicht enabled/active.${NC}\n"
    systemctl status wp-analyse.timer --no-pager -l 2>/dev/null || true
    return 1
}

run_auto_analysis() {
    if [ ! -f "$REPO_ROOT/Steuerung/wp-analyse.service" ]; then
        printf "${RED}Analyse-Unit fehlt. Bitte zuerst Option 20.3 ausfuehren.${NC}\n"
        return 1
    fi
    printf "${CYAN}Starte wp-analyse.service manuell ...${NC}\n"
    if ! sudo systemctl start wp-analyse.service; then
        printf "${RED}✗ Analyse-Service konnte nicht erfolgreich beendet werden.${NC}\n"
        journalctl -u wp-analyse.service -n 40 --no-pager 2>/dev/null || true
        return 1
    fi
    result=$(systemctl show wp-analyse.service -p Result --value 2>/dev/null)
    exit_status=$(systemctl show wp-analyse.service -p ExecMainStatus --value 2>/dev/null)
    if [ "$result" = "success" ] && [ "$exit_status" = "0" ]; then
        printf "${GREEN}✓ Analyse-Testlauf erfolgreich.${NC}\n"
        find "$REPO_ROOT/logs/analyse_auto" -maxdepth 1 -type f -printf '%TY-%Tm-%Td %TH:%TM  %p\n' 2>/dev/null | sort | tail -n 8
        return 0
    fi
    printf "${RED}✗ Analyse-Testlauf fehlgeschlagen: Result=%s ExecMainStatus=%s.${NC}\n" "$result" "$exit_status"
    journalctl -u wp-analyse.service -n 40 --no-pager 2>/dev/null || true
    return 1
}

analysis_menu() {
    while :; do
        clear
        printf "${BLUE}=========================================================${NC}\n"
        printf "                WP-Analyse-Verwaltung\n"
        printf "${BLUE}=========================================================${NC}\n"
        printf "1) Status und naechster Timer-Lauf\n"
        printf "2) Manuellen Testlauf starten\n"
        printf "3) Timer installieren / reparieren / aktivieren\n"
        printf "4) Timer deaktivieren\n"
        printf "5) Journal der Analyse (letzte 80 Zeilen)\n"
    printf "0) Zurueck zum Hauptmenue\n"
        printf "Choice: "
        read -r analysis_choice
        case "$analysis_choice" in
            1) analysis_status ;;
            2) run_auto_analysis ;;
            3) install_auto_analysis ;;
            4)
                if sudo systemctl disable --now wp-analyse.timer; then
                    printf "${GREEN}✓ wp-analyse.timer deaktiviert.${NC}\n"
                else
                    printf "${RED}✗ Timer konnte nicht deaktiviert werden.${NC}\n"
                fi
                ;;
            5) journalctl -u wp-analyse.service -n 80 --no-pager 2>/dev/null || true ;;
            0) return 0 ;;
            *) printf "${RED}Ungültige Auswahl: %s${NC}\n" "$analysis_choice" ;;
        esac
        wait_for_key
    done
}

# --- Header-Cache -------------------------------------------------------------
# Der Status-Header startet pro Durchlauf 4x git und einmal python3
# (manager_status.py). Wer sich durch die 20 Optionen bewegt, zahlt das bei
# jedem Zurueckkehren erneut. Deshalb wird der Header nur neu berechnet,
# wenn der Cache abgelaufen ist.
#
# WICHTIG: Die Zeitbasis ist bewusst kurz (20 s). Damit bleibt der Header
# bei langen Ansichten (tail -f laeuft Minuten) automatisch aktuell, ohne
# Navigation zu verzoegern. Aktionen, die den Zustand veraendern
# (Service-Restart, Deploy, Auto-Analyse), verwerfen den Cache aktiv -
# dort darf niemals ein alter Header stehen bleiben.
HEADER_CACHE_TTL=20
HEADER_CACHE_STAMP=0

header_cache_ist_alt() {
    _jetzt=$(date +%s 2>/dev/null || echo 0)
    case "$_jetzt:$HEADER_CACHE_STAMP" in
        *[!0-9:]*) return 0 ;;   # kaputte Zeitbasis -> neu berechnen
    esac
    [ $((_jetzt - HEADER_CACHE_STAMP)) -ge "$HEADER_CACHE_TTL" ] && return 0
    return 1
}

header_verwerfen() {
    HEADER_CACHE_STAMP=0
}

while true; do
    # Terminal leeren. Der Status-Header ist ueber 50 Zeilen lang; ohne
    # clear schob sich das Menue bei jedem Zurueckkehren weiter nach unten,
    # bis nichts mehr lesbar war. '\033[H\033[2J' (Home + Clear) braucht
    # kein externes Kommando - 'clear' ist auf einem schlanken Pi nicht
    # immer vorhanden. Nur bei echtem Terminal, damit Piped-Output ganz
    # bleibt (Testbetrieb mit WPS_MANAGER_* -Variablen).
    if [ -t 1 ]; then
        printf '\033[H\033[2J'
    fi

    # Header nur neu berechnen, wenn der Cache abgelaufen ist. Der Block
    # bis 'fi' unten startet 4x git und einmal python3 (manager_status.py).
    # Bei 20 Optionen und mehreren Rundwegen durch das Menue summiert sich
    # das spuerbar. Nach JEDER Aktion, die den Zustand aendert, wird der
    # Cache per header_verwerfen() verworfen - der Header ist damit nie
    # veraltet, auch nicht unmittelbar nach einem Service-Neustart.
    if header_cache_ist_alt; then

    # Status Informationen abrufen
    CUR_BRANCH=$(cd "$TARGET_DIR" && git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "Unknown")
    CUR_COMMIT=$(cd "$TARGET_DIR" && git log -1 --oneline 2>/dev/null || echo "No commits")

    # ---- Git: lokale Änderungen & Abstand zum Remote ----
    GIT_DIRTY=$(cd "$TARGET_DIR" && git status --porcelain -uno 2>/dev/null | wc -l | tr -d ' ')
    GIT_BEHIND=$(cd "$TARGET_DIR" && git rev-list --count "HEAD..@{u}" 2>/dev/null)
    [ -z "$GIT_BEHIND" ] && GIT_BEHIND="?"

    # ---- Produktionsdaten: nur CSV-Ende/letzter Snapshot, keine Vollfiles ----
    MANAGER_STATUS=$(python3 "$SCRIPT_DIR/manager_status.py" \
        "$HEATING_CSV" "$CYCLE_CSV" "$TARGET_DIR/last_state.txt" \
        "$TARGET_DIR/letzter_startfehler.txt" 2>/dev/null || true)
    # Startfehler (startfehler_meldung.py): Fehler VOR dem Logging-Setup stehen
    # weder im Programmlog noch im Header-Fehlerzaehler zuverlaessig - die
    # Steuerung kann dann in einer Neustartschleife haengen (Befund 30.11.2026).
    SF_ZUSTAND=$(status_value startfehler_zustand); [ -n "$SF_ZUSTAND" ] || SF_ZUSTAND="keiner"
    SF_AGE=$(status_value startfehler_age); [ -n "$SF_AGE" ] || SF_AGE="n/a"
    SF_PHASE=$(status_value startfehler_phase)
    SF_TEXT=$(status_value startfehler_text)
    COMP_VALUE=$(status_value compressor); [ -n "$COMP_VALUE" ] || COMP_VALUE="UNBEKANNT"
    COMP_SOURCE=$(status_value compressor_source); [ -n "$COMP_SOURCE" ] || COMP_SOURCE="n/a"
    COMP_AGE=$(status_value compressor_age); [ -n "$COMP_AGE" ] || COMP_AGE="n/a"
    HEATING_AGE=$(status_value heating_age); [ -n "$HEATING_AGE" ] || HEATING_AGE="n/a"
    CYCLE_COUNT=$(status_value cycle_count); [ -n "$CYCLE_COUNT" ] || CYCLE_COUNT="n/a"
    CYCLE_LAST=$(status_value cycle_last_end); [ -n "$CYCLE_LAST" ] || CYCLE_LAST="n/a"
    CYCLE_AGE=$(status_value cycle_age); [ -n "$CYCLE_AGE" ] || CYCLE_AGE="n/a"
    CYCLE_REASON=$(status_value cycle_last_reason); [ -n "$CYCLE_REASON" ] || CYCLE_REASON="n/a"

    # ---- Service-Status mit Details ----
    SVC_ENABLED=$(systemctl is-enabled wpsteuerung 2>/dev/null)
    [ -z "$SVC_ENABLED" ] && SVC_ENABLED="unbekannt"
    SVC_PID=""
    SVC_MEM=""
    SVC_SINCE=""
    SVC_RESTARTS=$(systemctl show wpsteuerung -p NRestarts --value 2>/dev/null)
    [ -z "$SVC_RESTARTS" ] && SVC_RESTARTS="n/a"
    if systemctl is-active --quiet wpsteuerung; then
        SVC_STATUS="${GREEN}✓ AKTIV${NC}"
        SVC_PID=$(systemctl show wpsteuerung -p MainPID --value 2>/dev/null)
        SVC_SINCE=$(systemctl show wpsteuerung -p ActiveEnterTimestamp --value 2>/dev/null)
        SVC_MEM=$(fmt_bytes "$(systemctl show wpsteuerung -p MemoryCurrent --value 2>/dev/null)")
    else
        SVC_STATUS="${RED}✗ INAKTIV${NC}"
    fi

    ANALYSIS_ENABLED=$(systemctl is-enabled wp-analyse.timer 2>/dev/null || true)
    ANALYSIS_ACTIVE=$(systemctl is-active wp-analyse.timer 2>/dev/null || true)
    [ -n "$ANALYSIS_ENABLED" ] || ANALYSIS_ENABLED="unbekannt"
    [ -n "$ANALYSIS_ACTIVE" ] || ANALYSIS_ACTIVE="inaktiv"
    ANALYSIS_NEXT=$(systemctl list-timers wp-analyse.timer --all --no-pager --no-legend 2>/dev/null | awk 'NR==1 {print $1 " " $2 " " $3}')
    [ -z "$ANALYSIS_NEXT" ] && ANALYSIS_NEXT="kein Lauf geplant"

    # SSH-Key-Status: nach einem Reboot ist der ssh-agent weg, der Key wird
    # nicht mehr angeboten und JEDER Deploy scheitert an
    # "Permission denied (publickey)". Das sieht man hier sofort, statt
    # es erst im Deploy-Fehler zu erfahren.
    SSH_KEY_STATE=""
    if [ -n "${SSH_AUTH_SOCK:-}" ] && ssh-add -l >/dev/null 2>&1; then
        SSH_KEY_STATE="${GREEN}✓ SSH-Key geladen${NC} (Deploy moeglich)"
    else
        SSH_KEY_STATE="${RED}✗ kein SSH-Key - Deploy schlaegt fehl${NC} (ssh-add ~/.ssh/id_ed25519)"
    fi

    # VPN / WireGuard Status
    if systemctl is-active --quiet wg-quick@wg0 2>/dev/null; then
        VPN_STATUS="${GREEN}✓ AKTIV${NC}"
        VPN_IP=$(wg show wg0 2>/dev/null | grep 'endpoint' | head -1 | awk '{print $2}' | cut -d: -f1)
        if [ -n "$VPN_IP" ]; then
            VPN_INFO=" ($VPN_IP)"
        else
            VPN_INFO=""
        fi
    else
        VPN_STATUS="${RED}✗ INAKTIV${NC}"
        VPN_INFO=""
    fi

    # ---- Startup-Diagnose: letzter Lauf sauber beendet? ----
    # Wichtig: Solange die Steuerung laeuft, steht in letzter_lauf.json
    # "sauber_beendet": false (wird erst im finally gesetzt). Deshalb wird die
    # PID aus der Datei mit der laufenden Service-PID verglichen - nur wenn sie
    # ABWEICHT, wurde der vorige Lauf wirklich abgebrochen (z. B. OOM-Kill).
    LAUF_JSON="$TARGET_DIR/letzter_lauf.json"
    LAUF_STATUS="${DIM}keine Info (Option 19)${NC}"
    if [ -f "$LAUF_JSON" ]; then
        LAUF_PID=$(grep -o '"pid"[[:space:]]*:[[:space:]]*[0-9]*' "$LAUF_JSON" 2>/dev/null | grep -o '[0-9]*')
        if grep -q '"sauber_beendet"[[:space:]]*:[[:space:]]*true' "$LAUF_JSON" 2>/dev/null; then
            LAUF_STATUS="${GREEN}✓ sauber beendet${NC}"
        elif [ -n "$LAUF_PID" ] && [ "$LAUF_PID" = "$SVC_PID" ]; then
            LAUF_STATUS="${GREEN}✓ läuft (aktiv)${NC}"
        else
            LAUF_STATUS="${RED}⚠ unsauber beendet -> Option 19${NC}"
        fi
    fi

    # ---- System-Infos ----
    HOST_UP=$(uptime -p 2>/dev/null | sed 's/^up //')
    DISK_LINE=$(df -P "$TARGET_DIR" 2>/dev/null | awk 'NR==2 {print $4 "|" $5}')
    DISK_AVAIL=${DISK_LINE%%|*}
    DISK_USEPCT=${DISK_LINE##*|}
    CPU_TEMP=""
    if command -v vcgencmd >/dev/null 2>&1; then
        CPU_TEMP=$(vcgencmd measure_temp 2>/dev/null | cut -d= -f2)
    elif [ -r /sys/class/thermal/thermal_zone0/temp ]; then
        CPU_TEMP="$(( $(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo 0) / 1000 ))°C"
    fi

    # ---- 24-h-Diagnose: bewusst Journal statt lebenslanger error.log-Zeilen ----
    # Die Log-Groesse wird ueber ALLE Dateien des Bestands summiert: das Log
    # rotiert taeglich, die aktive Datei enthaelt nur noch den laufenden Tag.
    # Ohne die Summe wuerde der Header "12K" anzeigen, obwohl 60 MB im
    # Archiv liegen.
    LOG_SIZE=""
    if [ -f "$LOG_FILE" ]; then
        LOG_SIZE=$(du -ch "$LOG_FILE" "$LOG_FILE".* 2>/dev/null | tail -n 1 | cut -f1)
    fi
    RECENT_ERROR_COUNT="n/a"
    LAST_ERR=""
    if command -v journalctl >/dev/null 2>&1; then
        RECENT_ERROR_COUNT=$(journalctl -u wpsteuerung --since '24 hours ago' --no-pager 2>/dev/null \
            | grep -Eic ' ERROR | CRITICAL |Traceback|Exception' || true)
        LAST_ERR=$(journalctl -u wpsteuerung --since '24 hours ago' --no-pager 2>/dev/null \
            | grep -E ' ERROR | CRITICAL |Traceback|Exception' | tail -n 1 | cut -c1-100)
    fi
    RECENT_OOM_COUNT="n/a"
    if command -v journalctl >/dev/null 2>&1; then
        RECENT_OOM_COUNT=$(journalctl -k --since '24 hours ago' --no-pager 2>/dev/null \
            | grep -Eic 'Out of memory|Killed process' || true)
    fi
    # Sensor-Defekt-Verdacht (priority_control WARNING 'liefert unplausiblen
    # Wert'): defekte DS18B20-Fuehler sind kein ERROR, wuerden aber ohne
    # eigene Zeile unsichtbar bleiben (Befund 07.10.2026).
    RECENT_SENSOR_WARN_COUNT="n/a"
    if command -v journalctl >/dev/null 2>&1; then
        RECENT_SENSOR_WARN_COUNT=$(journalctl -u wpsteuerung --since '24 hours ago' --no-pager 2>/dev/null \
            | grep -Eic 'liefert unplausiblen Wert' || true)
    fi

    # Cache erst jetzt fuellen - vorher waeren die Werte noch nicht berechnet.
    HEADER_CACHE_STAMP=$(date +%s 2>/dev/null || echo 0)
    fi   # header_cache_ist_alt

    # Terminal wurde oben bereits geleert (nur bei echtem TTY). Ein
    # unguarded 'clear' stand hier frueher: fehlt das Kommando auf dem Pi,
    # schrieb es eine Fehlermeldung und blieb wirkungslos.
    printf "${BLUE}=========================================================${NC}\n"
    printf "${BLUE}               WPSteuerung Manager %-21s${NC}\n" "$MANAGER_VERSION"
    printf "${BLUE}=========================================================${NC}\n"
    printf "Target:   %s\n" "$TARGET_DIR"
    printf "Manager:  %s (Menue: %s)\n" "$MANAGER_REPO" "$SCRIPT_DIR/wp-manager-menu.sh"
    printf "Branch:   ${YELLOW}%s${NC}" "$CUR_BRANCH"
    if [ -n "$GIT_DIRTY" ] && [ "$GIT_DIRTY" != "0" ]; then
        printf "  ${YELLOW}⚠ %s uncommittete Änderungen${NC}" "$GIT_DIRTY"
    fi
    printf "\n"
    printf "Commit:   %s\n" "$CUR_COMMIT"
    # ACHTUNG: Der Abstand zum Remote kommt aus dem LOKALEN Branch-Ref.
    # Es wird hier bewusst NICHT gefetcht - ein Fetch wuerde bei einem
    # passphrase-geschuetzten Key entweder 15 s blockieren (Timeout) oder
    # nach der Passphrase fragen. Die Anzeige sagt das jetzt auch, statt
    # "auf aktuellem Stand" zu behaupten und dabei einen veralteten
    # Stand zu vergleichen. Wer den echten Stand will: Option 4.
    printf "Remote:   "
    if [ "$GIT_BEHIND" = "0" ]; then
        printf "${GREEN}auf aktuellem Stand${NC} ${DIM}(laut lokalem Ref, kein Live-Fetch)${NC}\n"
    elif [ "$GIT_BEHIND" = "?" ]; then
        printf "${DIM}kein Upstream-Branch konfiguriert${NC}\n"
    else
        printf "${YELLOW}%s Commit(s) hinterher – Update empfohlen (Option 4)${NC} ${DIM}(laut lokalem Ref)${NC}\n" "$GIT_BEHIND"
    fi
    printf "Service:  %b" "$SVC_STATUS"
    if [ -n "$SVC_PID" ] && [ "$SVC_PID" != "0" ]; then
        printf "  ${DIM}PID %s${NC}" "$SVC_PID"
    fi
    if [ -n "$SVC_MEM" ] && [ "$SVC_MEM" != "n/a" ]; then
        printf "  ${DIM}RAM: %s${NC}" "$SVC_MEM"
    fi
    printf "  ${DIM}[autostart: %s]${NC}\n" "$SVC_ENABLED"
    if [ -n "$SVC_SINCE" ]; then
        printf "          ${DIM}läuft seit %s | NRestarts %s${NC}\n" "$SVC_SINCE" "$SVC_RESTARTS"
    else
        printf "          ${DIM}NRestarts %s${NC}\n" "$SVC_RESTARTS"
    fi
    case "$COMP_VALUE" in
        EIN) COMP_COLOR="$GREEN" ;;
        AUS) COMP_COLOR="$CYAN" ;;
        *) COMP_COLOR="$YELLOW" ;;
    esac
    printf "WP:        ${COMP_COLOR}%s${NC}  ${DIM}letzter bekannter Stand: %s (vor %s, %s)${NC}\n" \
        "$COMP_VALUE" "$COMP_VALUE" "$COMP_AGE" "$COMP_SOURCE"
    printf "CSV:       Temperaturdaten vor %s | Zyklen: %s, letzter vor %s (%s)\n" \
        "$HEATING_AGE" "$CYCLE_COUNT" "$CYCLE_AGE" "$CYCLE_LAST"
    printf "           letzter Zyklus: %s\n" "$CYCLE_REASON"
    # Modi-Zustand (Bademodus/Urlaubsmodus) - nach einem Deployment sieht man
    # sofort, ob ein Nutzer-Modus noch aktiv ist (modi_persistenz).
    MODI_LINE=""
    if [ -f "$TARGET_DIR/modi_zustand.json" ]; then
        MODI_LINE=$(python3 - "$TARGET_DIR/modi_zustand.json" 2>/dev/null <<'WPMODI'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        d = json.load(fh)
except Exception:
    sys.exit(0)
teile = []
if d.get("bademodus_aktiv"):
    teile.append("Bademodus AKTIV")
if d.get("urlaubsmodus_aktiv"):
    teile.append("Urlaubsmodus AKTIV")
if teile:
    print(" | ".join(teile))
WPMODI
)
    fi
    [ -n "$MODI_LINE" ] && printf "Modi:      ${YELLOW}%s${NC}\n" "$MODI_LINE"
    printf "Analyse:   Timer %s/%s, Autostart %s | nächst: %s\n" \
        "$ANALYSIS_ACTIVE" "$ANALYSIS_ENABLED" "$ANALYSIS_ENABLED" "$ANALYSIS_NEXT"
    printf "VPN:       %b%s\n" "$VPN_STATUS" "$VPN_INFO"
    # SSH-Key-Status: nach einem Reboot ist der ssh-agent weg, der Key wird
    # nicht mehr angeboten und JEDER Deploy scheitert an
    # "Permission denied (publickey)". Das sieht man hier sofort, statt
    # es erst im Deploy-Fehler zu erfahren.
    if [ -n "$SSH_KEY_STATE" ]; then
        printf "GitHub:    %b\n" "$SSH_KEY_STATE"
    fi
    printf "Lauf:      %b\n" "$LAUF_STATUS"
    case "$SF_ZUSTAND" in
        aktuell)
            printf "Startfehler: ${RED}⚠ vor %s (%s) - Steuerung läuft evtl. NICHT -> Option 27${NC}\n" \
                "$SF_AGE" "${SF_PHASE:-?}"
            [ -n "$SF_TEXT" ] && printf "  ${RED}➜ %s${NC}\n" "$SF_TEXT"
            ;;
        behoben)
            printf "Startfehler: ${DIM}zuletzt vor %s, seitdem läuft die Steuerung wieder (Option 27)${NC}\n" \
                "$SF_AGE"
            ;;
    esac
    SYS_LINE="System:   ${HOST_UP:-unbekannt}"
    [ -n "$CPU_TEMP" ] && SYS_LINE="$SYS_LINE | CPU $CPU_TEMP"
    if [ -n "$DISK_AVAIL" ]; then
        SYS_LINE="$SYS_LINE | Disk: $DISK_AVAIL frei ($DISK_USEPCT belegt)"
    fi
    printf "%s\n" "$SYS_LINE"
    # printf --  : dash (Dash) meldet sonst "Illegal option --", wenn die
    # Farbvariable leer ist (> kein TTY) und das Format mit '-' beginnt.
    printf -- "${BLUE}---------------------------------------------------------${NC}\n"
    if [ "$RECENT_ERROR_COUNT" != "n/a" ] && [ "$RECENT_ERROR_COUNT" != "0" ]; then
        printf "⚠ 24 h:     ${RED}%s Fehler/Traceback${NC}, OOM ${RED}%s${NC}\n" \
            "$RECENT_ERROR_COUNT" "$RECENT_OOM_COUNT"
        [ -n "$LAST_ERR" ] && printf "  ${RED}➜ %s${NC}\n" "$LAST_ERR"
    elif [ "$RECENT_ERROR_COUNT" = "0" ]; then
        printf "Diagnose:   24 h: ${GREEN}keine Fehler/Tracebacks${NC}, OOM: %s\n" "$RECENT_OOM_COUNT"
    else
        printf "Diagnose:   24-h-Journal nicht verfügbar\n"
    fi
    if [ "$RECENT_SENSOR_WARN_COUNT" != "n/a" ] && [ "$RECENT_SENSOR_WARN_COUNT" != "0" ]; then
        LAST_SENSOR_WARN=$(journalctl -u wpsteuerung --since '24 hours ago' --no-pager 2>/dev/null \
            | grep -Ei 'liefert unplausiblen Wert' | tail -n 1 | cut -c1-100)
        printf "Sensor:     ${RED}%s Defekt-Verdacht in 24 h${NC}\n" "$RECENT_SENSOR_WARN_COUNT"
        [ -n "$LAST_SENSOR_WARN" ] && printf "  ${RED}-> %s${NC}\n" "$LAST_SENSOR_WARN"
    fi
    [ -n "$LOG_SIZE" ] && printf "Log:        heizungssteuerung.log + Rotationen (%s gesamt)\n" "$LOG_SIZE"
    printf -- "${BLUE}---------------------------------------------------------${NC}\n\n"

    printf "1) 📜   Live-Logs (tail -f, Strg+C zurück zum Menü)\n"
    printf "2) 📄   Letzte Logzeilen (Standard 200, fragt nach Anzahl)\n"
    printf "3) ⚠️    Letzte Error-Log-Zeilen (Standard 200, fragt nach Anzahl)\n"
    printf "4) 🚀   Update & Deploy (WPSteuerung)\n"
    printf "5) 🔄   Restart Service\n"
    printf "6) ⏹️    Stop Service\n"
    printf "7) ▶️    Start Service\n"
    printf "8) 📂   List Files\n"
    printf "9) ☁️    Upload CSV + Monatsarchive to Catbox\n"
    printf "10) 🆕  Update WP-Manager (this script)\n"
    printf "11) 🔍  Query Logs by Time (enter datetime)\n"
    printf "12) ⏱️  Query Logs by Duration (last N hours)\n"
    printf "13) 📊  Service-Details (systemctl status)\n"
    printf "14) ☁️  Upload Log (alle Tage) to Catbox\n"
    printf "15) 📖  Entscheidungs-Log anzeigen (letzte Entscheidungen)\n"
    printf "16) ☁️  Upload Entscheidungslog (alle Generationen) to Catbox\n"
    printf "17) 📊  Zyklen-Analyse anzeigen (zyklen.csv)\n"
    printf "18) ☁️  Upload zyklen.csv (alle Analysen) to Catbox\n"
    printf "19) 🩺  Lauf-Status / letzte Abstuerze (letzter_lauf.json)\n"
    printf "20) ⏰  Auto-Analyse (Status, Testlauf, Timer, Journal)\n"
    printf "21) 🧠  Upload learning_data.json (+ Backups) to Catbox\n"
        printf "22) 🩺  Steuerungs-Health (API /health)\n"
    printf "23) 📈  Analyse-Qualitaet (quality_report.json)\n"
    printf "24) 🔑  API-Schluessel (erzeugen / anzeigen / entfernen)\n"
    printf "25) ⚙️   Steuerungs-Unit installieren / aktualisieren\n"
    printf "26) 🧹  Entwicklungswerkzeuge entfernen (ruff/mypy/pytest)\n"
    printf "28) 📦  Gesamt-Analyse-Paket (alle Datenarten, Zeitraum variabel)\n"

    printf "27) 🛑  Letzter Startfehler (letzter_startfehler.txt)\n"
    printf "0) ❌   Exit\n"
    echo ""
    printf "Choice: "
    CTRL_C_GEDRUECKT=0
    read -r choice
    # Strg+C an der Prompt-Zeile: nicht als "Ungueltige Auswahl" melden,
    # sondern einfach das Menue neu zeichnen.
    if [ "$CTRL_C_GEDRUECKT" = "1" ]; then
        continue
    fi

    case $choice in
        1)
            if [ ! -f "$LOG_FILE" ]; then
                printf "${RED}Logdatei nicht gefunden: %s${NC}\n" "$LOG_FILE"
            else
                printf "${YELLOW}Live-Logs (letzte 20 Zeilen) – Beenden mit Strg+C${NC}\n\n"
                # -F (follow by name) statt -f: bei der Rotation wird die Datei
                # umbenannt. "tail -f" haelt an der alten Datei fest und
                # zeigte danach nichts mehr an; "-F" oeffnet die Datei nach
                # der Rotation neu.
                tail -n 20 -F "$LOG_FILE"
            fi
            # Ohne dieses wait_for_key sprang das Menue nach dem tail direkt
            # weiter - die Ausgabe wurde ohne Pause weggescrollt.
            wait_for_key
            ;;
        2)
            if [ -f "$LOG_FILE" ]; then
                frage_zeilen "${CYAN}Wie viele Logzeilen anzeigen? (Enter = 200):${NC} " 200
                printf -- "${CYAN}--- Letzte %s Zeilen: %s ---${NC}\n" "$ZEILEN_ANTWORT" "$LOG_FILE"
                # Ueber log_query.py statt "tail": das Log rotiert taeglich, und
                # "tail" wuerde nur die aktive (winzige) Datei zeigen. Die
                # Historie der Vortage gaenge verloren.
                python3 "$TARGET_DIR/log_query.py" --tail --lines "$ZEILEN_ANTWORT" \
                    --log-path "$LOG_FILE" 2>&1 | zeige
            else
                printf "${RED}Logdatei nicht gefunden: %s${NC}\n" "$LOG_FILE"
            fi
            wait_for_key
            ;;
        3)
            if [ -f "$ERROR_LOG_FILE" ] && [ -s "$ERROR_LOG_FILE" ]; then
                frage_zeilen "${CYAN}Wie viele Error-Log-Zeilen anzeigen? (Enter = 200):${NC} " 200
                printf -- "${CYAN}--- Letzte %s Fehlerzeilen: %s ---${NC}\n" "$ZEILEN_ANTWORT" "$ERROR_LOG_FILE"
                # Auch hier ueber log_query.py: das Error-Log rotiert ebenfalls,
                # und "tail" wuerde die aelteren Fehlertage unterschlagen.
                python3 "$TARGET_DIR/log_query.py" --tail --lines "$ZEILEN_ANTWORT" \
                    --log-path "$ERROR_LOG_FILE" 2>&1 | zeige
            elif [ -f "$ERROR_LOG_FILE" ]; then
                printf "${GREEN}error.log ist leer – keine Fehler!${NC}\n"
            else
                printf "${RED}error.log nicht gefunden: %s${NC}\n" "$ERROR_LOG_FILE"
            fi
            wait_for_key
            ;;
        4)
            # WPS_DEPLOY_NO_RELOAD: rpi-deploy.sh beendet sich danach sauber,
            # statt sich selbst neu zu starten. Grund: sonst landet man nach
            # dem Update in einer ZWEITEN Runde des Deploy-Menues, statt
            # direkt wieder im Manager zu sein.
            WPS_DEPLOY_NO_RELOAD=1 sh "$SCRIPT_DIR/rpi-deploy.sh"
            header_verwerfen
            wait_for_key
            # Der Deploy hat evtl. auch dieses Menue-Skript aktualisiert.
            # Neu laden ueber den Launcher - damit greift dessen Syntax-
            # und Last-Good-Pruefung und der Manager zeigt den neuen Stand.
            exec sh "$SCRIPT_DIR/wp-manager.sh" "$@"
            ;;
        5)
            printf "${CYAN}Starte Service neu und verifiziere...${NC}\n"
            verify_service_action restart wpsteuerung
            header_verwerfen
            wait_for_key
            ;;
        6)
            printf "${YELLOW}Der Dienst steuert Heizung, Solar und Legionellenprophylaxe.${NC}\n"
            printf "Trotzdem jetzt stoppen? (j/N): "
            read -r stop_reply
            case "$stop_reply" in
                [Jj]*) ;;
                *) printf "Abbruch - Dienst laeuft weiter.\n"; wait_for_key; continue ;;
            esac
            printf "${CYAN}Stoppe Service und verifiziere...${NC}\n"
            verify_service_action stop wpsteuerung
            header_verwerfen
            wait_for_key
            ;;
        7)
            printf "${CYAN}Starte Service und verifiziere...${NC}\n"
            verify_service_action start wpsteuerung
            header_verwerfen
            wait_for_key
            ;;
        8) ls -la "$TARGET_DIR"; wait_for_key ;;
        9)
            # Nicht nur die aktuelle CSV: die Monatsarchive (heizungsdaten_
            # 2026-09.csv usw.) liegen daneben und sind Teil der Historie.
            upload_bestand csv "$HEATING_CSV" "heizungsdaten"
            wait_for_key
            ;;
        10)
            printf "${CYAN}Aktualisiere WP-Manager (nur Fast-Forward)...${NC}\n"
            safe_manager_update "$MANAGER_REPO"
            update_rc=$?
            if [ "$update_rc" -eq 10 ]; then
                sleep 1
                exec sh "$SCRIPT_DIR/wp-manager.sh" "$@"
            fi
            wait_for_key
            ;;

        11)
            printf "${CYAN}Bis zu welchem Datum/Uhrzeit zurueck?${NC}\n"
            printf "Format: ${YELLOW}YYYY-MM-DD HH:MM:SS${NC} (z.B. ${GREEN}2026-08-08 16:00:00${NC})\n"
            printf "Eingabe: "
            read -r log_target
            if [ -z "$log_target" ]; then
                printf "${RED}Keine Eingabe, Abbruch.${NC}\n"
                wait_for_key
            else
                frage_zeilen "${CYAN}Wieviele Zeilen? (Enter = 50):${NC} " 50
                query_logs_by_time "$log_target" "$ZEILEN_ANTWORT"
            fi
            ;;
        12)
            frage_zahl "${CYAN}Letzte wieviele Stunden anzeigen? (z.B. 2, 4, 24 – Enter = 2):${NC} " 2 1 "" "Stundenzahl"
            log_hours="$ZAHL_ANTWORT"
            frage_zeilen "${CYAN}Wieviele Zeilen? (Enter = 200):${NC} " 200
            query_logs_by_duration "$log_hours" "$ZEILEN_ANTWORT"
            ;;
        13)
            systemctl status wpsteuerung --no-pager -l 2>/dev/null \
                || journalctl -u wpsteuerung -n 50 --no-pager 2>/dev/null \
                || printf "${RED}Service 'wpsteuerung' nicht gefunden.${NC}\n"
            wait_for_key
            ;;
        14)
            # Das Betriebslog rotiert taeglich (heizungssteuerung.log.2026-10-19,
            # ...). Die aktive Datei enthaelt nur noch den laufenden Tag - ohne
            # die Generationen waere der Upload praktisch leer.
            upload_bestand log "$LOG_FILE" "heizungssteuerung"
            wait_for_key
            ;;
        15) show_entcheidungs_log ;;
        16)
            ENT_LOG_FILE="${WPS_ENT_LOG_FILE:-$TARGET_DIR/entscheidungs_log.jsonl}"
            # Das Entscheidungslog rotiert in Generationen (.old.1 ... .old.7).
            # Nur die aktive Datei hochzuladen verliert den grossten Teil.
            upload_bestand jsonl "$ENT_LOG_FILE" "entscheidungs_log"
            wait_for_key
            ;;
        17)
            ZYKLEN_CSV=$(finde_zyklen_csv)
            if [ -z "$ZYKLEN_CSV" ]; then
                printf "${RED}Keine zyklen.csv gefunden. Der erste Eintrag entsteht nach"
                printf " einem abgeschlossenen Kompressorzyklus;${NC}\n"
                printf "                alternativ Option 20 (Auto-Analyse) ausfuehren.\n"
                wait_for_key
            else
                frage_zeilen "${CYAN}Wie viele Zyklen anzeigen? (Enter = 20):${NC} " 20
                zyk_n="$ZEILEN_ANTWORT"
                printf "${CYAN}Zyklus-Historie: %s${NC}\n" "$ZYKLEN_CSV"
                # BOM (UTF-8-Signatur) bleibt als Spalte 1 sichtbar
                if command -v column >/dev/null 2>&1; then
                    {
                        echo
                        head -n1 "$ZYKLEN_CSV"
                        tail -n "$zyk_n" "$ZYKLEN_CSV"
                    } | column -s ';' -t
                else
                    tail -n "$zyk_n" "$ZYKLEN_CSV"
                fi
                # Endgruende der angezeigten Zyklen zaehlen - die Spalte 7/8
                # direkt zu lesen ist bei 20 Zeilen schwer; die Summe zeigt
                # sofort, ob etwas Unbekanntes/Ungepflegtes durchlaeuft.
                if command -v awk >/dev/null 2>&1; then
                    printf "${CYAN}--- Endgruende (letzte %s Zyklen) ---${NC}\n" "$zyk_n"
                    awk -F';' 'NR>1 { g[$7]++; if ($8 == "unbekannt") u++ }
                        END { for (k in g) printf "  %-22s %s\n", k, g[k];
                              if (u) printf "  %-22s %s\n", "reason_code=unbekannt", u }' \
                        "$ZYKLEN_CSV"
                fi
                # Zusaetzlich: die zyklen.csv aus den Analyse-Laeufen. Vorher
                # war nur die laufende Historie sichtbar - die Auswertungen
                # aus logs/analyse_*/ blieben unberuecksichtigt.
                zyk_weitere=$(python3 "$TARGET_DIR/datenbestand.py" --art zyklen \
                    --pfad "$ZYKLEN_CSV" --suchverzeichnis "$REPO_ROOT/logs" \
                    2>/dev/null | grep -v -F -x "$ZYKLEN_CSV")
                if [ -n "$zyk_weitere" ]; then
                    printf "\n${CYAN}=== Weitere Auswertungen (logs/analyse_*) ===${NC}\n"
                    printf '%s\n' "$zyk_weitere" | while IFS= read -r _z; do
                        [ -n "$_z" ] || continue
                        printf "\n${CYAN}--- %s (%s Zeilen) ---${NC}\n" "$_z" \
                            "$(wc -l < "$_z" 2>/dev/null | tr -d ' ')"
                        tail -n 5 "$_z"
                    done
                fi
                wait_for_key
            fi
            ;;
        18)
            ZYKLEN_CSV=$(finde_zyklen_csv)
            if [ -n "$ZYKLEN_CSV" ]; then
                # Alle zyklen.csv: die laufende Historie PLUS die aus den
                # Analyse-Laeufen unter logs/analyse_*/.
                upload_bestand zyklen "$ZYKLEN_CSV" "zyklen" "$REPO_ROOT/logs"
            else
                printf "${RED}Fehler: keine zyklen.csv gefunden.${NC}\n"
            fi
            wait_for_key
            ;;
        20) analysis_menu ;;
        21)
            # Lerndaten + die Sicherungskopien daneben (.korrupt-...).
            upload_bestand lern "$LEARNING_JSON" "learning_data"
            wait_for_key
            ;;
        19)
            LAUF_JSON="$TARGET_DIR/letzter_lauf.json"
            printf "${CYAN}=== Lauf-Status / letzte Abstuerze ===${NC}\n"
            if [ -f "$LAUF_JSON" ]; then
                printf "${DIM}Datei: %s${NC}\n" "$LAUF_JSON"
                cat "$LAUF_JSON"
                printf "\n\n"
            else
                printf "${YELLOW}letzter_lauf.json existiert noch nicht.${NC}\n"
                printf "${DIM}(wird beim naechsten Start der Steuerung angelegt)${NC}\n\n"
            fi

            printf "${CYAN}--- Bewertung (startup_diagnose) ---${NC}\n"
            (
                cd "$TARGET_DIR" || exit 1
                WPS_STEER_DIR="$TARGET_DIR" python3 "$SCRIPT_DIR/startup_report.py" \
                    2>&1 | zeige
            )

            wait_for_key
            ;;
        22) show_control_health ;;
        23) show_analysis_quality ;;
        24) api_key_menu ;;
        25) stuerung_unit_installieren ;;
        26)
            dev_werkzeuge_entfernen
            wait_for_key
            ;;
        27)
            SF_DATEI="$TARGET_DIR/letzter_startfehler.txt"
            printf "${CYAN}=== Letzter Startfehler ===${NC}\n"
            if [ -f "$SF_DATEI" ]; then
                printf "${DIM}Datei: %s${NC}\n" "$SF_DATEI"
                printf "${DIM}Status: %s (vor %s)${NC}\n\n" "$SF_ZUSTAND" "$SF_AGE"
                zeige < "$SF_DATEI"
                printf "\n${DIM}Meldung an Healthcheck (/fail) und Telegram erfolgt je Fehler hoechstens alle 30 min.${NC}\n"
                printf "${DIM}Journal: journalctl -u wpsteuerung -n 80 --no-pager${NC}\n"
                printf "\n${YELLOW}Datei loeschen (Anzeige im Header zuruecksetzen)? [j/N]: ${NC}"
                read -r sf_antwort
                case "$sf_antwort" in
                    j|J|ja|Ja)
                        rm -f "$SF_DATEI" "$TARGET_DIR/startfehler_meldung.json"
                        printf "${GREEN}Gelöscht.${NC}\n"
                        header_verwerfen
                        ;;
                esac
            else
                printf "${GREEN}Kein Startfehler verzeichnet.${NC}\n"
                printf "${DIM}(%s existiert nicht)${NC}\n" "$SF_DATEI"
            fi
            wait_for_key
            ;;
        28)
            upload_gesamtpaket
            wait_for_key
            ;;

        0) exit 0 ;;
        *)
            printf "${RED}Ungültige Auswahl: '%s'${NC}\n" "$choice"
            sleep 1
            ;;
    esac
done
