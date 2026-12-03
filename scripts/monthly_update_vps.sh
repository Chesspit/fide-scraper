#!/usr/bin/env bash
# Monatslauf und Anreicherung auf dem VPS ELO (Review F-21, seit Dezember 2026).
# Läuft per cron auf dem Host (nicht im Container) und startet je einen
# Einmal-Container aus deploy/infomaniak/docker-compose.yml (Profil "jobs"):
#
#   monthly  täglich 09:00 UTC  scripts/monthly_update.sh im Dienst "monthly":
#            Listenprüfung (2./14./28.), Import, Korrektur, Listen-Gruppen,
#            Datenprüfung. Ohne Anreicherung.
#   enrich   So 02:00 UTC       scripts/resolve_opponents.py --pending im Dienst
#            "enrich" (1,6 GB RAM, deshalb nachts und nur wöchentlich).
#
# crontab -e (Benutzer pit):
#   0 9 * * *  /opt/fide-scraper/scripts/monthly_update_vps.sh monthly
#   0 2 * * 0  /opt/fide-scraper/scripts/monthly_update_vps.sh enrich
#
# Von Hand (z. B. Listenprüfung erzwingen):
#   FIDE_FORCE_LIST_CHECK=1 /opt/fide-scraper/scripts/monthly_update_vps.sh monthly
#
# ANHALTEN: ~/HOLD_FIDE_MONTHLY_UPDATE (wie bisher) hält beide Jobs an.
# ALERTING: Ping-URL des Healthchecks-Checks «ELO Monatslauf» in
#   ~/.config/fide-scraper/monthly_healthcheck_url (nicht im Repo).
#   monthly meldet /start, Erfolg und /fail; enrich meldet nur /fail (und /log
#   bei Erfolg), damit der tägliche Check vom Monatslauf getragen wird.
# LOGS: ~/backups/fide-scraper/monthly.log bzw. resolve/pending.log —
#   pull_backup_macmini.sh holt sie nach ~/backups/fide-scraper/vps/ auf den Mac.

set -uo pipefail

JOB="${1:-}"
case "$JOB" in
    monthly|enrich) ;;
    *) echo "Aufruf: $0 monthly|enrich" >&2; exit 2 ;;
esac

REPO="${FIDE_REPO:-/opt/fide-scraper}"
COMPOSE_DIR="$REPO/deploy/infomaniak"
LOG_DIR="${FIDE_LOG_DIR:-$HOME/backups/fide-scraper}"
HOLD_FILE="${FIDE_HOLD_FILE:-$HOME/HOLD_FIDE_MONTHLY_UPDATE}"
HC_URL_FILE="${HC_URL_FILE:-$HOME/.config/fide-scraper/monthly_healthcheck_url}"
LOCK_FILE="/tmp/fide-${JOB}.lock"

case "$JOB" in
    monthly) LOG="$LOG_DIR/monthly.log" ;;
    enrich)  mkdir -p "$LOG_DIR/resolve"; LOG="$LOG_DIR/resolve/pending.log" ;;
esac
mkdir -p "$LOG_DIR"

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') [$JOB] $*" >> "$LOG"; }

HC_URL="${HC_URL:-$(cat "$HC_URL_FILE" 2>/dev/null || true)}"
[ -n "$HC_URL" ] || log "WARNUNG: keine Ping-URL in $HC_URL_FILE – läuft ohne Alerting"

# hc <suffix> [nachricht]: "" = Erfolg, /start, /fail, /log. Ein fehlgeschlagener
# Ping bricht nie ab.
hc() {
    [ -n "$HC_URL" ] || return 0
    curl -fsS -m 10 --retry 3 -o /dev/null --data-raw "${2:-}" "${HC_URL}$1" \
        || log "WARNUNG: Healthchecks-Ping '${1:-success}' fehlgeschlagen"
}

# Doppellauf verhindern (cron + Handaufruf). flock gibt die Sperre beim Ende
# des Prozesses von selbst frei, auch nach einem Absturz.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log "Ein anderer Lauf ist noch aktiv ($LOCK_FILE) — überspringe."
    exit 0
fi

if [ -e "$HOLD_FILE" ]; then
    log "ANGEHALTEN per $HOLD_FILE — Grund: $(head -n 1 "$HOLD_FILE")"
    # Bewusst angehalten ist kein Ausfall: Check weiter grün halten.
    [ "$JOB" = "monthly" ] && hc "" "angehalten per HOLD"
    exit 0
fi

[ "$JOB" = "monthly" ] && hc /start

cd "$COMPOSE_DIR" || { log "FEHLER: $COMPOSE_DIR fehlt"; hc /fail "Compose-Ordner fehlt"; exit 1; }

# FIDE_FORCE_* aus der Umgebung reicht docker-compose.yml an den Container weiter.
docker compose --profile jobs run --rm -T "$JOB" >> "$LOG" 2>&1
rc=$?

if [ "$rc" = "0" ]; then
    log "fertig (Exit 0)"
    if [ "$JOB" = "monthly" ]; then hc "" "ok"; else hc /log "Anreicherung ok"; fi
else
    # 137 = vom Speicherlimit (mem_limit) beendet
    msg="Exit $rc$([ "$rc" = "137" ] && echo ' (Speicherlimit?)') — siehe $LOG"
    log "FEHLER: $msg"
    hc /fail "$JOB: $msg
$(tail -n 20 "$LOG")"
fi
exit "$rc"
