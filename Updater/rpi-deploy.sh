#!/bin/sh
# Raspberry Pi WPSteuerung Deployment Script (POSIX-sh kompatibel)
# Verwendung: ./rpi-deploy.sh  (oder: bash rpi-deploy.sh)

set -e

# Farben fuer Output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

# Konfiguration
REPO_DIR="/home/patrik/WPSteuerung"
SERVICE_NAME="wpsteuerung"

# Absoluter Pfad zu diesem Skript (fuer Neustart nach cd)
SCRIPT_PATH=$(readlink -f "$0" 2>/dev/null || realpath "$0" 2>/dev/null || echo "$0")
SCRIPT_DIR=$(dirname "$SCRIPT_PATH")

# SSH-Key sicherstellen. Ohne laufenden ssh-agent (nach einem Reboot) wird
# der Key nicht angeboten und JEDER 'git fetch' scheitert an
# "Permission denied (publickey)" - auch wenn die Datei vorhanden ist.
# Das Menue macht das ebenfalls; hier hilft es beim direkten Aufruf.
if [ -f "$SCRIPT_DIR/ssh_agent.sh" ]; then
    . "$SCRIPT_DIR/ssh_agent.sh"
fi

# Hilfsfunktion fuer farbigen Output (POSIX-konform)
# Verwendung: color_print $COLOR "Nachricht"
color_print() {
    printf "%b%s%b\n" "$1" "$2" "$NC"
}

# Bewahrt lokale getrackte Aenderungen als Patch + Statusliste auf. Es wird
# nichts gestasht, ueberschrieben oder verworfen.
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
    git -C "$repo" rev-parse HEAD > "$backup_dir/base-commit.txt" || return 1
    printf '%s\n' "$backup_dir"
}

# Setzt den lokalen Branch auf den Remote-Stand, WENN der Dateistand
# identisch ist. Nuetzt das bei einer umgeschriebenen Historie:
#
#   BUGFIX (22.10.2026): Ein Force-Push (z.B. History-Aufraeumen mit
#   Rebase) ersetzt die Commits auf dem Remote. Der Pi hat dann die
#   alten Commits und `git pull --ff-only` scheitert mit
#   "Not possible to fast-forward" - der Deploy bricht ab, obwohl
#   inhaltlich NICHTS geaendert wurde.
#
#   Sicherheitsregel: Zurueckgesetzt wird nur, wenn Tree-Hash von HEAD
#   und origin/<branch> IDENTISCH sind. Dann aendert der Reset den
#   Dateistand um nichts - er ersetzt nur die Historie.
#
#   Bei unterschiedlichem Dateistand wird NICHT zurueckgesetzt: dann
#   waere es ein echter Codewechsel, der eine Entscheidung des
#   Betreibers braucht (Merge, Cherry-Pick oder manueller Reset).
#
#   Gibt 0 zurueck, wenn der Branch jetzt auf origin/<branch> steht.
reset_bei_identischem_dateistand() {
    _branch="$1"   # ohne POSIX-`local`: Globale mit _-Praefix
    _lokal_tree=""
    _remote_tree=""

    if ! git rev-parse --verify --quiet "origin/$_branch" >/dev/null 2>&1; then
        return 1
    fi

    _lokal_tree=$(git rev-parse "HEAD^{tree}" 2>/dev/null || echo "")
    _remote_tree=$(git rev-parse "origin/$_branch^{tree}" 2>/dev/null || echo "")

    if [ -z "$_lokal_tree" ] || [ -z "$_remote_tree" ]; then
        return 1
    fi

    if [ "$_lokal_tree" != "$_remote_tree" ]; then
        # Echter inhaltlicher Unterschied - kein Reset. Der Betreiber
        # entscheidet (Merge, Cherry-Pick, manueller Reset).
        color_print "$RED" "Dateistand weicht ab (lokal $_lokal_tree / remote $_remote_tree)."
        color_print "$YELLOW" "Kein automatisches Zuruecksetzen - bitte manuell zusammenfuehren."
        return 1
    fi

    color_print "$YELLOW" "Historie auf dem Pi weicht ab, Dateistand ist aber IDENTISCH."
    color_print "$YELLOW" "Setze den Branch auf origin/$_branch zurueck (aendert keinen Code)."
    #
    # BUGFIX (22.10.2026): bewusst 'git reset --soft', NICHT '--hard'.
    # '--hard' wuerde uncommittete Aenderungen an getrackten Dateien
    # vernichten - das verbietet der Test
    # 'test_updater_verwirft_lokale_aenderungen_nicht' zu Recht. Der
    # Deploy darf NIE lokale Arbeit zerstoeren. '--soft' bewegt nur den
    # Branch-Zeiger und laesst Index und Arbeitsverzeichnis unberuehrt
    # - bei identischem Dateistand ist das exakt dasselbe Ergebnis,
    # ohne irgendeine Datei anzufassen.
    if git reset --soft "origin/$_branch" >/dev/null 2>&1; then
        color_print "$GREEN" "Branch auf origin/$_branch zurueckgesetzt.${NC}"
        return 0
    fi
    color_print "$RED" "FEHLER: 'git reset --soft' fehlgeschlagen."
    return 1
}

# Unit aus dem Repo nach /etc/systemd/system uebertragen, wenn sie sich
# geaendert hat.
#
# Warum das noetig ist: ein Deploy holt den neuen Code (immer nur
# Fast-Forward, siehe unten) und startet den Dienst neu. Die Unit in
# /etc/systemd/system bleibt dabei, wie sie ist. Auf dem Pi fehlten dadurch
# zwei entscheidende Zeilen, und beide fallen still aus:
#   * EnvironmentFile=-/etc/wpssteuerung/api.env  -> WPS_API_KEY wird nie
#     gelesen, jede Schreibroute antwortet 503 (auch /control, also der
#     Not-Aus),
#   * RestartPreventExitStatus=42                 -> Restart=always startet
#     den Dienst nach einem Not-Aus nach 10 Sekunden wieder.
# Der Menuepunkt 25 im wp-manager holt das von Hand nach; hier passiert es
# bei jedem Deploy, damit die Unit nicht erneut driftet.
sync_service_unit() {
    quelle="$REPO_DIR/Steuerung/wpsteuerung.service"
    ziel="/etc/systemd/system/wpsteuerung.service"

    if [ ! -f "$quelle" ]; then
        color_print "$YELLOW" "  Hinweis: $quelle fehlt - Unit nicht synchronisiert."
        return 0
    fi
    if [ -f "$ziel" ] && cmp -s "$quelle" "$ziel"; then
        printf "  Unit: bereits aktuell\n"
        return 0
    fi

    printf "${CYAN}  Unit weicht ab - uebertrage nach %s${NC}\n" "$ziel"
    if [ -f "$ziel" ]; then
        if sudo cp -p "$ziel" "$ziel.bak" 2>/dev/null; then
            printf "  Vorherige Unit gesichert: %s.bak\n" "$ziel"
        else
            color_print "$YELLOW" "  Warnung: alte Unit nicht sicherbar"
        fi
    fi
    if ! sudo install -m 0644 "$quelle" "$ziel"; then
        color_print "$RED" "  FEHLER: Unit konnte nicht kopiert werden."
        return 1
    fi
    if ! sudo systemctl daemon-reload; then
        color_print "$RED" "  FEHLER: daemon-reload fehlgeschlagen."
        return 1
    fi
    printf "${GREEN}  Unit aktualisiert, daemon-reload ausgefuehrt.${NC}\n"
    return 0
}

# BUGFIX (22.10.2026): Der Analyse-Timer wird mitdeployt.
#
# Warum das noetig ist: `wp-analyse.timer` erzeugt taeglich um 04:30 den
# Qualitaetsbericht, den die WebApp unter "Analyse-Qualitaet" anzeigt und
# den `/analysis/quality` ausliefert. Bisher hat der Deploy NUR die
# `wpsteuerung.service` synchronisiert - der Timer wurde weder
# installiert noch aktiviert. Auf einem frischen Pi fehlte er dadurch
# komplett, und die WebApp zeigte dauerhaft "Nicht verfuegbar", ohne
# dass der Betreiber den Grund erkannte.
#
# Der Timer ist additiv: fehlt die Unit im Repo, wird nur ein Hinweis
# ausgegeben (kein Deploy-Abbruch).
sync_analyse_timer() {
    _timer_quelle="$REPO_DIR/Steuerung/wp-analyse.timer"
    _service_quelle="$REPO_DIR/Steuerung/wp-analyse.service"
    _timer_ziel="/etc/systemd/system/wp-analyse.timer"
    _service_ziel="/etc/systemd/system/wp-analyse.service"

    if [ ! -f "$_timer_quelle" ] || [ ! -f "$_service_quelle" ]; then
        color_print "$YELLOW" "  Hinweis: Analyse-Unit fehlt im Repo - Timer nicht synchronisiert."
        return 0
    fi

    _geaendert=0
    if [ ! -f "$_timer_ziel" ] || ! cmp -s "$_timer_quelle" "$_timer_ziel"; then
        if ! sudo install -m 0644 "$_timer_quelle" "$_timer_ziel"; then
            color_print "$YELLOW" "  Warnung: Analyse-Timer nicht kopierbar"
            return 0
        fi
        _geaendert=1
    fi
    if [ ! -f "$_service_ziel" ] || ! cmp -s "$_service_quelle" "$_service_ziel"; then
        if ! sudo install -m 0644 "$_service_quelle" "$_service_ziel"; then
            color_print "$YELLOW" "  Warnung: Analyse-Service nicht kopierbar"
            return 0
        fi
        _geaendert=1
    fi

    if [ "$_geaendert" = "1" ]; then
        sudo systemctl daemon-reload || true
        printf "  Analyse-Unit aktualisiert.\n"
    fi

    # Der Timer wird aktiviert (nur einmal noetig, danach ist er aktiv).
    if ! systemctl is-enabled wp-analyse.timer >/dev/null 2>&1; then
        if sudo systemctl enable --now wp-analyse.timer >/dev/null 2>&1; then
            printf "${GREEN}  Analyse-Timer aktiviert (taeglich 04:30).${NC}\n"
        else
            color_print "$YELLOW" "  Warnung: Analyse-Timer nicht aktivierbar"
        fi
    else
        printf "  Analyse-Timer: bereits aktiv\n"
    fi
    return 0
}

verify_service_restart() {
    service_name="$1"
    old_pid=$(systemctl show "$service_name" -p MainPID --value 2>/dev/null || true)
    old_restarts=$(systemctl show "$service_name" -p NRestarts --value 2>/dev/null || true)
    case "$old_pid" in ''|*[!0-9]*) old_pid=0 ;; esac
    case "$old_restarts" in ''|*[!0-9]*) old_restarts=0 ;; esac
    if ! sudo systemctl restart "$service_name"; then
        color_print "$RED" "FEHLER: systemctl restart ist fehlgeschlagen."
        return 1
    fi
    sleep 2
    new_pid=$(systemctl show "$service_name" -p MainPID --value 2>/dev/null || true)
    new_restarts=$(systemctl show "$service_name" -p NRestarts --value 2>/dev/null || true)
    case "$new_pid" in ''|*[!0-9]*) new_pid=0 ;; esac
    case "$new_restarts" in ''|*[!0-9]*) new_restarts=0 ;; esac
    if ! systemctl is-active --quiet "$service_name" || [ "$new_pid" -le 0 ]; then
        color_print "$RED" "FEHLER: Service ist nicht stabil aktiv (MainPID=$new_pid)."
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    fi
    if [ "$old_pid" -gt 0 ] && [ "$new_pid" -eq "$old_pid" ]; then
        color_print "$RED" "FEHLER: Neustart hat die MainPID nicht gewechselt ($new_pid)."
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    fi
    if [ "$new_restarts" -gt "$old_restarts" ]; then
        color_print "$RED" "FEHLER: Service ist direkt in einen Crash gelaufen (NRestarts $old_restarts -> $new_restarts)."
        journalctl -u "$service_name" -n 30 --no-pager 2>/dev/null || true
        return 1
    fi
    color_print "$GREEN" "Service-Neustart verifiziert: MainPID=$new_pid, NRestarts=$new_restarts."
}

# Nach einem Pull kann sich auch DIESES Skript geaendert haben - dann muss es
# neu geladen werden. Wird das Deploy aus dem Manager-Menue gestartet, setzt
# dieses WPS_DEPLOY_NO_RELOAD=1: dann wird NICHT neu gestartet, sondern
# sauber beendet. Grund: der Menueprozess laeuft weiter und startet sich
# anschliessend ueber den Launcher selbst neu - damit landet man direkt
# wieder im (dann aktuellen) Manager, statt in einer zweiten Runde des
# Deploy-Menues zu landen.
reload_oder_ende() {
    if [ -n "${WPS_DEPLOY_NO_RELOAD:-}" ]; then
        exit 0
    fi
    exec sh "$SCRIPT_PATH" "$@"
}

# Holt Remote-Infos fuer die ANZEIGE. Bewusst nicht-interaktiv
# (BatchMode=yes): ssh fragt dann KEINE Passphrase ab, sondern meldet sofort
# den Fehler. Sonst wartet der Aufruf im 15-s-Timeout auf eine Passphrase,
# die der Nutzer an dieser Stelle nicht erwartet - der Fetch laeuft dann in
# den Timeout und es erscheint die FALSCHE Meldung "offline", obwohl das
# Netz in Ordnung war und nur der SSH-Key nicht freigeschaltet ist.
#
# FETCH_STATUS: 0 = ok, 1 = Netzwerk/Host, 2 = SSH-Authentifizierung,
#               3 = sonstiges
FETCH_STATUS=0
FETCH_OUTPUT=""
# Klassifiziert die Ausgabe eines fehlgeschlagenen 'git fetch'.
#   1 = Netzwerk/Host nicht erreichbar
#   2 = SSH-Key nicht akzeptiert (KEIN Netzproblem!)
#   3 = sonstige Ursache
#
# Wichtig: Das Netz- und das Key-Problem muessen unterscheidbar sein. Vorher
# stand in den Fehlerpfaden fest "print_fetch_hint 1" - es wurde also immer
# "Netz/WireGuard pruefen" gemeldet, auch wenn der SSH-Key schuld war. Das
# fuehrte bei der Fehlersuche in die falsche Richtung.
klassifiziere_fetch_fehler() {
    case "$1" in
        *"Permission denied"*|*"publickey"*|*"Host key verification failed"*|\
        *"Too many authentication failures"*|*"Bad configuration option"*|\
        *"Could not open a connection to your authentication agent"*|\
        *"Load key "*|*"sign_and_send_pubkey"*|*"no matching host key"*|\
        *"agent refused"*)
            echo 2 ;;
        *"Could not resolve hostname"*|*"Couldn't resolve hostname"*|\
        *"Temporary failure in name resolution"*|*"Connection refused"*|\
        *"Connection timed out"*|*"Operation timed out"*|\
        *"No route to host"*|*"Network is unreachable"*|\
        *"Connection reset"*|*"Could not read from remote repository"*)
            echo 1 ;;
        *)
            echo 3 ;;
    esac
}

fetch_remote_info() {
    FETCH_STATUS=0
    FETCH_OUTPUT=""
    _fetch_rc=0
    # Vorhandene GIT_SSH_COMMAND erhalten und BatchMode nur ergaenzen.
    _ssh_cmd="${GIT_SSH_COMMAND:+$GIT_SSH_COMMAND }-o BatchMode=yes"
    if command -v timeout >/dev/null 2>&1; then
        FETCH_OUTPUT=$(GIT_SSH_COMMAND="$_ssh_cmd" timeout 15 git fetch --all 2>&1) || _fetch_rc=1
    else
        FETCH_OUTPUT=$(GIT_SSH_COMMAND="$_ssh_cmd" git fetch --all 2>&1) || _fetch_rc=1
    fi
    if [ "$_fetch_rc" = "0" ]; then
        return 0
    fi
    FETCH_STATUS=$(klassifiziere_fetch_fehler "$FETCH_OUTPUT")
    return 0
}

# Meldet einen fehlgeschlagenen 'git fetch' mit der RICHTIGEN Ursache.
# $1 = Ausgabe des git-fetch, $2 = Kontext (z. B. "Option 1")
melde_fetch_fehler() {
    _status=$(klassifiziere_fetch_fehler "$1")
    case "$_status" in
        2)
            color_print "$RED" "FEHLER: 'git fetch' fehlgeschlagen - der SSH-Key wurde nicht akzeptiert."
            color_print "$YELLOW" "Das ist KEIN Netzproblem - der Key fehlt oder seine Passphrase wurde nicht abgefragt."
            ;;
        1)
            color_print "$RED" "FEHLER: 'git fetch' fehlgeschlagen - GitHub nicht erreichbar."
            color_print "$YELLOW" "Bitte Netz/WireGuard pruefen und erneut versuchen."
            ;;
        *)
            color_print "$RED" "FEHLER: 'git fetch' fehlgeschlagen."
            ;;
    esac
    print_fetch_hint "$_status" "$1"
}

# Erklaert das Ergebnis von fetch_remote_info knapp und faktisch korrekt.
print_fetch_hint() {
    case "$1" in
        0) : ;;
        1)
            color_print "$YELLOW" "Hinweis: GitHub nicht erreichbar (Netzwerk/Host)."
            color_print "$YELLOW" "        Angaben basieren auf dem letzten erfolgreichen Fetch."
            ;;
        2)
            color_print "$YELLOW" "Hinweis: SSH-Key nicht freigeschaltet - KEIN Netzproblem."
            color_print "$YELLOW" "        Der Key hat eine Passphrase, die hier nicht abgefragt werden kann."
            color_print "$YELLOW" "        Rueckstand daher ungeprueft. Option 1 fragt die Passphrase interaktiv ab."
            color_print "$YELLOW" "        Dauerhaft abhilfreich:  ssh-add ~/.ssh/id_ed25519  (vor dem Menue starten)"
            ;;
        *)
            color_print "$YELLOW" "Hinweis: Remote-Abfrage fehlgeschlagen."
            color_print "$YELLOW" "        Angaben basieren auf dem letzten erfolgreichen Fetch."
            color_print "$YELLOW" "        Ursache: $2"
            ;;
    esac
}

color_print "$CYAN" "========================================="
color_print "$CYAN" "  WPSteuerung Deployment auf Raspberry Pi"
color_print "$CYAN" "========================================="

# Pruefe ob Repository existiert
if [ ! -d "$REPO_DIR" ]; then
    color_print "$RED" "Fehler: Repository nicht gefunden in $REPO_DIR"
    color_print "$YELLOW" "Fuehre erst die Ersteinrichtung durch!"
    exit 1
fi

cd "$REPO_DIR"
# Remote-Refs aktualisieren, damit "wie viele Commits hinten"-Anzeigen
# (hier und im wp-manager.sh Header) aktuell sind. Der Fehlerfall wird
# klassifiziert, statt alles als "offline" zu melden.
fetch_remote_info
FETCH_FAILED=$FETCH_STATUS

# Zeige aktuellen Branch
CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [ "$CURRENT_BRANCH" = "HEAD" ]; then
    printf "\n"
    color_print "$RED" "WARNUNG: Du befindest dich im 'detached HEAD' Zustand!"
    color_print "$YELLOW" "Deine Commits koennten verloren gehen. Empfohlen: Zu einem Branch wechseln."
else
    printf "\n"
    color_print "$YELLOW" "Aktueller Branch: $CURRENT_BRANCH"
fi

# Zeige Git Status (ohne untracked files)
printf "\n"
color_print "$CYAN" "Git Status (ohne untracked files):"
git status -uno --short

# Blockiere jeden Git-Schritt bei lokalen getrackten Aenderungen. Der Snapshot
# ersetzt bewusst keine benutzerkontrollierte Commit-/Stash-Aufloesung.
if [ -n "$(git status -uno --porcelain)" ]; then
    color_print "$RED" "ABBRUCH: Lokale Aenderungen an getrackten Dateien!"
    git status -uno --short | head -n 10
    BACKUP_DIR=$(backup_local_changes "$REPO_DIR") || {
        color_print "$RED" "FEHLER: Lokale Aenderungen konnten nicht gesichert werden."
        exit 1
    }
    color_print "$YELLOW" "Kein Pull/Checkout ausgefuehrt. Snapshot: $BACKUP_DIR"
    color_print "$YELLOW" "Bitte Aenderungen committen/stashen oder manuell zusammenfuehren."
    exit 1
fi

# Zeige Abstand zum Remote-Branch (Entscheidungshilfe fuer Option 1)
UPSTREAM=$(git rev-parse --abbrev-ref --symbolic-full-name "@{u}" 2>/dev/null || true)
[ -z "$UPSTREAM" ] && UPSTREAM="origin/$CURRENT_BRANCH"
BEHIND=$(git rev-list --count "HEAD..$UPSTREAM" 2>/dev/null || echo "?")

printf "\n"
if [ "$FETCH_FAILED" != "0" ]; then
    print_fetch_hint "$FETCH_FAILED" "$FETCH_OUTPUT"
fi
if [ "$CURRENT_BRANCH" = "HEAD" ]; then
    : # detached HEAD: keine sinnvolle Vergleichsmoeglichkeit
elif [ "$BEHIND" = "?" ]; then
    color_print "$YELLOW" "Kein Upstream-Branch konfiguriert (kein Vergleich moeglich)."
elif [ "$FETCH_FAILED" != "0" ]; then
    # "auf dem neuesten Stand" waere hier eine unbelegte Behauptung: der
    # Vergleich beruht auf dem letzten erfolgreichen Fetch, nicht auf dem
    # aktuellen Remote-Stand.
    color_print "$YELLOW" "Vergleich mit '$UPSTREAM' ungeprueft (laut letztem Fetch: $BEHIND Commit(s) Rueckstand)."
else
    if [ "$BEHIND" = "0" ]; then
        color_print "$GREEN" "Lokal ist auf dem neuesten Stand von '$UPSTREAM'."
    else
        color_print "$YELLOW" "Lokal haengt $BEHIND Commit(s) hinter '$UPSTREAM' zurueck – Option 1 holt sie."
    fi
fi

# Hauptmenue
printf "\n${CYAN}Was moechtest du tun?${NC}\n"
printf "1. Code aktualisieren (aktuellen Branch pullen)\n"
printf "2. Branch wechseln\n"
printf "3. Branch wechseln UND aktualisieren\n"
printf "4. Nur Service neu starten\n"
printf "5. Status anzeigen\n"
printf "6. WireGuard installieren/prüfen\n"
printf "0. Abbrechen\n"

printf "Waehle (0-6): "
read -r choice

case "$choice" in
    1)
        if [ "$CURRENT_BRANCH" = "HEAD" ]; then
            color_print "$RED" "FEHLER: Update im detached HEAD ist nicht erlaubt. Bitte zuerst einen Branch waehlen."
            exit 1
        fi
        printf "\n${CYAN}Hole Informationen von GitHub...${NC}\n"
        # OHNE BatchMode: hier darf (und soll) ssh nach der Passphrase fragen.
        # Die Ausgabe wird erfasst, um die URSACHE zu erkennen (SSH-Key oder
        # Netzwerk) - vorher stand hier fest "Netzwerk", auch wenn der Key
        # schuld war. Die Passphrase-Abfrage laeuft ueber /dev/tty und
        # bleibt sichtbar.
        _fetch_out=$(git fetch --all 2>&1)
        if [ $? -ne 0 ]; then
            [ -n "$_fetch_out" ] && printf '%s\n' "$_fetch_out"
            melde_fetch_fehler "$_fetch_out"
            exit 1
        fi

        # Informationen über aktuellen Stand
        CUR_COMMIT=$(git rev-parse --short HEAD)
        CUR_DATE=$(git log -1 --format=%cd --date=format:'%d.%m.%Y %H:%M')
        CUR_MSG=$(git log -1 --format=%s)

        # Informationen über Remote Stand
        REM_COMMIT=$(git rev-parse --short "origin/$CURRENT_BRANCH")
        REM_DATE=$(git log -1 --format=%cd --date=format:'%d.%m.%Y %H:%M' "origin/$CURRENT_BRANCH")
        REM_MSG=$(git log -1 --format=%s "origin/$CURRENT_BRANCH")

        color_print "$YELLOW" "Aktueller Code (Lokal):"
        printf "  Commit: %s\n" "$CUR_COMMIT"
        printf "  Datum:  %s\n" "$CUR_DATE"
        printf "  Info:   %s\n" "$CUR_MSG"

        printf "\n"
        color_print "$CYAN" "Neuer Code (GitHub):"
        printf "  Commit: %s\n" "$REM_COMMIT"
        printf "  Datum:  %s\n" "$REM_DATE"
        printf "  Info:   %s\n" "$REM_MSG"

                                                printf "\nUpdate durchfuehren? (j/n): "
        read -r confirm
        if [ "$confirm" = "j" ] || [ "$confirm" = "J" ]; then
            printf "\n${CYAN}Aktualisiere Branch '%s' (nur Fast-Forward)...${NC}\n" "$CURRENT_BRANCH"
            if git pull --ff-only origin "$CURRENT_BRANCH"; then
                printf "${GREEN}Code aktualisiert!${NC}\n"
            elif reset_bei_identischem_dateistand "$CURRENT_BRANCH"; then
                # Historie auf dem Pi war veraltet (z.B. nach einem
                # Force-Push), der Dateistand ist aber identisch.
                printf "${GREEN}Code ist aktuell.${NC}\n"
            else
                # Unter `set -e` wuerde das Skript hier still beenden. Stattdessen
                # klar benennen - und der Service bleibt unveraendert laufen.
                color_print "$RED" "FEHLER: 'git pull --ff-only' fehlgeschlagen - Code nicht aktualisiert."
                color_print "$YELLOW" "Der Service wurde NICHT neu gestartet."
                exit 1
            fi
            if systemctl is-active --quiet "$SERVICE_NAME"; then
                # Erst die Unit, dann der Neustart. Sonst laeuft der neue
                # Code noch mit der alten Unit - auf dem Pi monatelang so.
                if ! sync_service_unit; then
                    color_print "$RED" "FEHLER: Unit-Synchronisierung fehlgeschlagen."
                    color_print "$YELLOW" "Der Service wurde NICHT neu gestartet."
                    exit 1
                fi
                # BUGFIX (22.10.2026): Den Analyse-Timer mitdeployen.
                # Er erzeugt den Qualitaetsbericht fuer die WebApp.
                sync_analyse_timer
                printf "${CYAN}Starte Service neu und verifiziere...${NC}\n"
                verify_service_restart "$SERVICE_NAME"
            else
                printf "${YELLOW}Service ist nicht aktiv, ueberspringe Neustart.${NC}\n"
            fi
            printf "${CYAN}Starte Skript neu um Aenderungen zu laden...${NC}\n"
            sleep 1
            reload_oder_ende "$@"
        else
            color_print "$YELLOW" "Update abgebrochen."
            reload_oder_ende "$@"
        fi
        ;;

        2)
        printf "\n${CYAN}Hole neueste Branch-Informationen...${NC}\n"
        # Passphrase darf hier interaktiv abgefragt werden (kein BatchMode).
        _fetch_out=$(git fetch --all 2>&1)
        if [ $? -ne 0 ]; then
            [ -n "$_fetch_out" ] && printf '%s\n' "$_fetch_out"
            melde_fetch_fehler "$_fetch_out"
            exit 1
        fi
        printf "\n${CYAN}Verfuegbare Branches:${NC}\n"
        git branch -a | grep -v HEAD
        printf "Zu welchem Branch wechseln? (z.B. master/refactoring-wip): "
        read -r raw_branch

        # Bereinige Branch-Namen und validiere sie als echte Git-Referenz.
        target_branch=$(printf '%s\n' "$raw_branch" | sed -e 's|^remotes/origin/||' -e 's|^origin/||')
        case "$target_branch" in
            -*|'')
                color_print "$RED" "FEHLER: Ungueltiger Branch-Name: $target_branch"
                exit 1
                ;;
        esac
        if ! git check-ref-format "refs/heads/$target_branch" >/dev/null 2>&1; then
            color_print "$RED" "FEHLER: Ungueltiger Branch-Name: $target_branch"
            exit 1
        fi

        printf "${CYAN}Wechsle zu Branch '%s'...${NC}\n" "$target_branch"

        if git show-ref --verify --quiet "refs/heads/$target_branch"; then
            git checkout "$target_branch"
        elif git show-ref --verify --quiet "refs/remotes/origin/$target_branch"; then
            printf "${YELLOW}Branch '%s' lokal nicht gefunden. Erzeuge Tracking-Branch...${NC}\n" "$target_branch"
            git checkout -b "$target_branch" "origin/$target_branch"
        else
            color_print "$RED" "FEHLER: Branch existiert weder lokal noch auf origin: $target_branch"
            exit 1
        fi

        printf "${GREEN}Zu Branch '%s' gewechselt!${NC}\n" "$target_branch"
        printf "Service neu starten? (j/n): "
        read -r reply
        case "$reply" in
            [Jj]*)
                verify_service_restart "$SERVICE_NAME"
                ;;
        esac
        ;;

        3)
        printf "\n${CYAN}Hole neueste Branch-Informationen...${NC}\n"
        # Passphrase darf hier interaktiv abgefragt werden (kein BatchMode).
        _fetch_out=$(git fetch --all 2>&1)
        if [ $? -ne 0 ]; then
            [ -n "$_fetch_out" ] && printf '%s\n' "$_fetch_out"
            melde_fetch_fehler "$_fetch_out"
            exit 1
        fi
        printf "\n${CYAN}Verfuegbare Branches:${NC}\n"
        git branch -a | grep -v HEAD
        printf "Zu welchem Branch wechseln? (z.B. master/refactoring-wip): "
        read -r raw_branch

        # Bereinige Branch-Namen und validiere sie als echte Git-Referenz.
        target_branch=$(printf '%s\n' "$raw_branch" | sed -e 's|^remotes/origin/||' -e 's|^origin/||')
        case "$target_branch" in
            -*|'')
                color_print "$RED" "FEHLER: Ungueltiger Branch-Name: $target_branch"
                exit 1
                ;;
        esac
        if ! git check-ref-format "refs/heads/$target_branch" >/dev/null 2>&1; then
            color_print "$RED" "FEHLER: Ungueltiger Branch-Name: $target_branch"
            exit 1
        fi
        if ! git show-ref --verify --quiet "refs/remotes/origin/$target_branch"; then
            color_print "$RED" "FEHLER: Ziel-Branch existiert auf origin nicht: $target_branch"
            exit 1
        fi

        # Informationen über aktuellen Stand
        CUR_COMMIT=$(git rev-parse --short HEAD)
        CUR_DATE=$(git log -1 --format=%cd --date=format:'%d.%m.%Y %H:%M')
        CUR_MSG=$(git log -1 --format=%s)

        # Informationen über Ziel-Branch Stand
        REM_COMMIT=$(git rev-parse --short "origin/$target_branch")
        REM_DATE=$(git log -1 --format=%cd --date=format:'%d.%m.%Y %H:%M' "origin/$target_branch")
        REM_MSG=$(git log -1 --format=%s "origin/$target_branch")

        color_print "$YELLOW" "Aktueller Code (Lokal):"
        printf "  Branch: %s\n" "$CURRENT_BRANCH"
        printf "  Commit: %s\n" "$CUR_COMMIT"
        printf "  Datum:  %s\n" "$CUR_DATE"
        printf "  Info:   %s\n" "$CUR_MSG"

        printf "\n"
        color_print "$CYAN" "Ziel-Branch (GitHub):"
        printf "  Branch: %s\n" "$target_branch"
        printf "  Commit: %s\n" "$REM_COMMIT"
        printf "  Datum:  %s\n" "$REM_DATE"
        printf "  Info:   %s\n" "$REM_MSG"

        printf "\nWechsel und Update durchfuehren? (j/n): "
        read -r confirm
        if [ "$confirm" = "j" ] || [ "$confirm" = "J" ]; then
            printf "${CYAN}Wechsle zu Branch '%s'...${NC}\n" "$target_branch"

            # Pruefe ob Branch lokal existiert, sonst erstelle Tracking-Branch.
            if git show-ref --verify --quiet "refs/heads/$target_branch"; then
                git checkout "$target_branch"
            else
                git checkout -b "$target_branch" "origin/$target_branch"
            fi

            if git pull --ff-only origin "$target_branch"; then
                printf "${GREEN}Branch gewechselt und aktualisiert!${NC}\n"
            elif reset_bei_identischem_dateistand "$target_branch"; then
                # Historie umgeschrieben, Dateistand aber identisch.
                # Wie Option 1: kein Fehler - der Dateistand stimmt, der
                # Service wird unten neu gestartet.
                printf "${GREEN}Branch ist aktuell (Dateistand identisch).${NC}\n"
            else
                # Unter `set -e` wuerde das Skript hier still beenden.
                color_print "$RED" "FEHLER: 'git pull --ff-only' fehlgeschlagen - Branch nicht aktualisiert."
                color_print "$YELLOW" "Der Service wurde NICHT neu gestartet."
                exit 1
            fi
            if systemctl is-active --quiet "$SERVICE_NAME"; then
                if ! sync_service_unit; then
                    color_print "$RED" "FEHLER: Unit-Synchronisierung fehlgeschlagen."
                    color_print "$YELLOW" "Der Service wurde NICHT neu gestartet."
                    exit 1
                fi
                # BUGFIX (22.10.2026): Den Analyse-Timer mitdeployen.
                # Er erzeugt den Qualitaetsbericht fuer die WebApp.
                sync_analyse_timer
                printf "${CYAN}Starte Service neu und verifiziere...${NC}\n"
                verify_service_restart "$SERVICE_NAME"
            else
                printf "${YELLOW}Service ist nicht aktiv, ueberspringe Neustart.${NC}\n"
            fi
            printf "${CYAN}Starte Skript neu um Aenderungen zu laden...${NC}\n"
            sleep 1
            reload_oder_ende "$@"
        else
            color_print "$YELLOW" "Abgebrochen."
            reload_oder_ende "$@"
        fi
        ;;

    4)
        printf "${CYAN}Starte Service neu und verifiziere...${NC}\n"
        verify_service_restart "$SERVICE_NAME"
        ;;

        5)
        printf "\n${CYAN}=========================================${NC}\n"
        printf "${GREEN}=== Aktueller Status ===${NC}\n"
        printf "${CYAN}=========================================${NC}\n"
        printf "  Branch:        ${YELLOW}%s${NC}\n" "$(git rev-parse --abbrev-ref HEAD)"
        printf "  Letzter Commit: %s\n" "$(git log -1 --oneline)"

        # Remote-Infos frisch holen (Fehlerursache wird klassifiziert)
        fetch_remote_info
        STATUS_UPSTREAM=$(git rev-parse --abbrev-ref --symbolic-full-name "@{u}" 2>/dev/null || true)
        [ -z "$STATUS_UPSTREAM" ] && STATUS_UPSTREAM="origin/$(git rev-parse --abbrev-ref HEAD)"
        STATUS_BEHIND=$(git rev-list --count "HEAD..$STATUS_UPSTREAM" 2>/dev/null || echo "?")
        STATUS_DIRTY=$(git status --porcelain | wc -l | tr -d ' ')

        printf "  Upstream:      %s\n" "$STATUS_UPSTREAM"
        if [ "$FETCH_STATUS" = "0" ]; then
            printf "  Rueckstand:    %s Commit(s) hinter '%s'\n" "$STATUS_BEHIND" "$STATUS_UPSTREAM"
        else
            printf "  Rueckstand:    ${YELLOW}ungeprueft (Remote-Abfrage fehlgeschlagen)${NC}\n"
        fi
        printf "  Lokale Aend.:  %s Datei(en)\n" "$STATUS_DIRTY"
        if [ "$FETCH_STATUS" != "0" ]; then
            print_fetch_hint "$FETCH_STATUS" "$FETCH_OUTPUT"
        fi

        if systemctl is-active --quiet "$SERVICE_NAME"; then
            printf "  Service:       ${GREEN}✓ AKTIV${NC}\n"
        else
            printf "  Service:       ${RED}✗ INAKTIV${NC}\n"
        fi
        printf "${CYAN}=========================================${NC}\n"
        printf "\n"
        ;;

    6)
        printf "\n${CYAN}=== WireGuard Setup ===${NC}\n"
        if ! command -v wg > /dev/null 2>&1; then
             printf "${YELLOW}WireGuard ist nicht installiert. Installiere...${NC}\n"
             sudo apt-get update
             sudo apt-get install -y wireguard
             printf "${GREEN}WireGuard installiert.${NC}\n"
        else
             printf "${GREEN}WireGuard ist bereits installiert.${NC}\n"
        fi
        if [ ! -f "/etc/wireguard/wg0.conf" ]; then
            printf "${YELLOW}Konfiguration /etc/wireguard/wg0.conf nicht gefunden.${NC}\n"
            printf "Du musst die Konfiguration manuell erstellen oder Schl\344ssel generieren.\n"
            printf "Beispiel:\n  wg genkey | tee privatekey | wg pubkey > publickey\n  sudo nano /etc/wireguard/wg0.conf\n"
        else
            printf "${GREEN}Konfiguration gefunden.${NC}\n"
            printf "WireGuard Service (re)starten? (j/n): "
            read -r reply
            case "$reply" in
                [Jj]*)
                    sudo systemctl enable wg-quick@wg0
                    sudo systemctl restart wg-quick@wg0
                    printf "${GREEN}WireGuard Service neu gestartet.${NC}\n"
                    ;;
            esac
        fi
        if command -v wg > /dev/null 2>&1; then
             printf "\n${CYAN}WireGuard Status:${NC}\n"
             sudo wg show
             printf "\n${CYAN}IP-Adressen:${NC}\n"
             ip -4 a show wg0 | grep inet || true
        fi
        ;;

    0)
        printf "${YELLOW}Abgebrochen.${NC}\n"
        exit 0
        ;;

    *)
        printf "${RED}Ungueltige Auswahl!${NC}\n"
        exit 1
        ;;
esac

printf "\n${GREEN}=== Aktueller Status ===${NC}\n"
printf "Branch: %s\n" "$(git rev-parse --abbrev-ref HEAD)"
printf "Letzter Commit: %s\n" "$(git log -1 --oneline)"

if systemctl is-active --quiet "$SERVICE_NAME"; then
    printf "Service: ${GREEN}AKTIV${NC}\n"
else
    printf "Service: ${RED}INAKTIV${NC}\n"
fi

printf "\n${CYAN}Fertig!${NC}\n"
