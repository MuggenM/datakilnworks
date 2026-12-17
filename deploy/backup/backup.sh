#!/usr/bin/env bash
# One backup of a Docker Compose deployment: copied while it runs, finished while its services are paused for a moment, checked, encrypted for
# a public key. See README.md in this folder. Usage: backup.sh [--config FILE] [--label before-<commit>]
set -euo pipefail
umask 077

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CONFIG=/etc/dkw-backup.conf
LABEL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG=${2:?--config needs a file}; shift 2 ;;
    --label) LABEL=${2:?--label needs a text}; shift 2 ;;
    *) echo "usage: backup.sh [--config FILE] [--label TEXT]" >&2; exit 2 ;;
  esac
done

say() { echo "$(date '+%F %T') $*"; }
stop_early() { echo "backup not started: $*" >&2; exit 2; }

[ -f "$CONFIG" ] || stop_early "no settings file $CONFIG (see backup.conf.example)"
# The file is run as part of this script, and this script is root on the server.
[ -z "$(find -L "$CONFIG" -maxdepth 0 -perm /022)" ] || stop_early "$CONFIG can be written by others (chmod 600)"
if grep -q "AGE-SECRET-KEY" "$CONFIG"; then stop_early "$CONFIG holds a PRIVATE key: take it off this server, only the public one (age1...) belongs here"; fi

PROJECT_DIR=/opt/datakilnworks PROJECT="" BACKUP_DIR="" WORK_DIR=/var/lib/dkw-backup RECIPIENT="" KEEP_DAYS=14 PAUSE_LIMIT=60 PING_URL="" EXTRA_CONTAINERS=""
IMAGE=localspark-lakehouse-notebook
# Called with ok|fail and one line of text without names of files or data. The settings file may define its own.
dkw_backup_report() {
  [ -n "$PING_URL" ] || return 0
  local url=$PING_URL
  [ "$1" = ok ] || url="$url/fail"
  curl -fsS -m 10 --retry 3 --data-raw "$2" -o /dev/null "$url"
}
# shellcheck source=/dev/null
. "$CONFIG"
PROJECT=${PROJECT:-$(basename "$PROJECT_DIR")}

[[ "$LABEL" =~ ^[A-Za-z0-9-]{0,60}$ ]] || stop_early "a label holds only letters, digits and -"
[[ "$RECIPIENT" =~ ^age1[a-z0-9]+$ ]] || stop_early "RECIPIENT must be the public key (age1...)"
[[ "$KEEP_DAYS" =~ ^[1-9][0-9]*$ && "$PAUSE_LIMIT" =~ ^[1-9][0-9]*$ ]] || stop_early "KEEP_DAYS and PAUSE_LIMIT are whole numbers"
[ -d "$PROJECT_DIR" ] || stop_early "no folder $PROJECT_DIR"
[ -d "$BACKUP_DIR" ] || stop_early "no folder BACKUP_DIR='$BACKUP_DIR'"
for tool in docker age flock; do command -v "$tool" > /dev/null || stop_early "$tool is not installed"; done
mkdir -p "$WORK_DIR"

exec 9>> "$WORK_DIR/lock"
flock -n 9 || stop_early "another backup is already running"

STAGING="$WORK_DIR/staging"
HELPER="dkw-backup-$PROJECT"
PAUSED=()
WATCHDOG=""
RESULT="the backup stopped unexpectedly"

clean_up() {                  # the helper container and the staging folder (its files belong to other users: removed from a container)
  docker ps -aq --filter "label=dkw.backup=$PROJECT" | xargs -r docker rm -f > /dev/null 2>&1 || true
  if [ -d "$STAGING" ]; then
    docker run --rm --network none --entrypoint find -v "$STAGING:/staging" "$IMAGE" /staging -mindepth 1 -delete > /dev/null 2>&1 || true
    rmdir "$STAGING" 2> /dev/null || { [ ! -d "$STAGING" ] || say "warning: $STAGING could not be removed"; }
  fi
  rm -f "$WORK_DIR"/*.partial
}

unpause() {
  local id
  for id in ${PAUSED[@]+"${PAUSED[@]}"}; do
    if [ "$(docker inspect -f '{{.State.Paused}}' "$id" 2> /dev/null)" = true ]; then docker unpause "$id" > /dev/null || true; fi
  done
  PAUSED=()
  case "$WATCHDOG" in
    "") ;;
    unit:*) systemctl stop "${WATCHDOG#unit:}.timer" > /dev/null 2>&1 || true ;;
    *) kill -- "-$WATCHDOG" 2> /dev/null || true ;;
  esac
  WATCHDOG=""
}

finish() {
  local code=$?
  trap - EXIT
  set +e
  unpause
  clean_up
  if [ "$code" -eq 0 ]; then
    dkw_backup_report ok "$RESULT" || say "warning: the success could not be reported"
  else
    say "FAILED: $RESULT"
    dkw_backup_report fail "$RESULT" || say "warning: the failure could not be reported"
  fi
  exit "$code"
}
trap finish EXIT
trap 'RESULT="the backup was interrupted"; exit 130' INT TERM HUP

fail() { RESULT="$*"; exit 1; }

# The containers of one service of this deployment, running or not.
ids() { docker ps "${@:2}" -q --no-trunc --filter "label=com.docker.compose.project=$PROJECT" --filter "label=com.docker.compose.service=$1"; }

# Where a container's folder comes from: the volume's name or the folder on the host.
source_of() {
  docker inspect -f '{{range .Mounts}}{{if eq .Destination "'"$2"'"}}{{if eq .Type "volume"}}{{.Name}}{{else}}{{.Source}}{{end}}{{end}}{{end}}' "$1"
}

clean_up                      # of a run that was killed
mkdir "$STAGING" "$STAGING/settings"

STUDIO=$(ids datakilnworks-studio -a | head -1)
[ -n "$STUDIO" ] || fail "no studio container of the project $PROJECT"
IMAGE=$(docker inspect -f '{{.Image}}' "$STUDIO")    # the helper runs the version of the deployment
MOUNTS=()
for name in warehouse notebooks dbt_project secrets compute-secrets portal-state; do
  from=$(source_of "$STUDIO" "/workspace/$name")
  [ -z "$from" ] || MOUNTS+=(-v "$from:/src/$name:ro")
done
SANDBOX=$(ids notebook-sandbox -a | head -1)
if [ -n "$SANDBOX" ]; then
  from=$(source_of "$SANDBOX" /sandbox/state)
  [ -z "$from" ] || MOUNTS+=(-v "$from:/src/sandbox-state:ro")
fi
# The Postgres gateway's TLS key and certificate (made once, at its first start; not paused): without them clients must trust a new one.
PG_GATEWAY=$(ids pg-gateway -a | head -1)
if [ -n "$PG_GATEWAY" ]; then
  from=$(source_of "$PG_GATEWAY" /var/lib/dkw-pg-tls)
  [ -z "$from" ] || MOUNTS+=(-v "$from:/src/pg-gateway-tls:ro")
fi
# Containers of no Compose project of this deployment whose data belongs in it (EXTRA_CONTAINERS, e.g. an S3 server): every volume and
# folder they mount, as extra/<container>/<folder>; they are paused with the services.
EXTRA=()
read -ra names <<< "$EXTRA_CONTAINERS"
for name in ${names[@]+"${names[@]}"}; do
  [[ "$name" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || fail "EXTRA_CONTAINERS: '$name' is not a container name"
  id=$(docker inspect -f '{{.Id}}' --type container "$name" 2> /dev/null) || fail "EXTRA_CONTAINERS: no container $name"
  EXTRA+=("$id")
  while IFS=$'\t' read -r kind from dest; do
    case "$kind" in volume | bind) ;; *) continue ;; esac
    dir=${dest#/}; dir=${dir//\//_}
    MOUNTS+=(-v "$from:/src/extra/$name/${dir:-root}:ro")
  done < <(docker inspect -f '{{range .Mounts}}{{printf "%s\t%s\t%s\n" .Type (or .Name .Source) .Destination}}{{end}}' "$id")
done

# Root in this container only to read and keep files of every owner: no network, no other rights. Compose's own builds label the image
# with the project and service, and a container inherits them: emptied, or the helper counts as a studio and is paused with them.
docker run -d --name "$HELPER" --label "dkw.backup=$PROJECT" --label com.docker.compose.project= --label com.docker.compose.service= --network none --log-driver none --init --cap-drop ALL --cap-add DAC_OVERRIDE \
  --cap-add CHOWN --cap-add FOWNER --cap-add FSETID --security-opt no-new-privileges "${MOUNTS[@]}" -v "$STAGING:/staging" \
  -v "$HERE/backup_tool.py:/tool.py:ro" --entrypoint sleep "$IMAGE" infinity > /dev/null || fail "the helper container did not start"
tool() { docker exec "${@:2}" "$HELPER" python -I /tool.py "$1"; }

BYTES=$(tool size) || fail "the data could not be measured"
for folder in "$WORK_DIR" "$BACKUP_DIR"; do
  free=$(df -PB1 "$folder" | awk 'NR==2 {print $4}')
  [ "$free" -gt $((BYTES * 3)) ] || fail "not enough free disk space"
done

say "copying $((BYTES / 1048576)) MB while the services run"
tool copy || fail "the copy failed"

RUNNING=()
for service in datakilnworks-studio datakilnworks-portal notebook-sandbox $(docker ps --filter "label=com.docker.compose.project=$PROJECT" \
    --format '{{.Label "com.docker.compose.service"}}' | grep '^compute-node-' | sort -u || true); do
  for id in $(ids "$service"); do
    if [ "$(docker inspect -f '{{.State.Status}}' "$id")" = running ]; then RUNNING+=("$id"); fi
  done
done
for id in ${EXTRA[@]+"${EXTRA[@]}"}; do
  if [ "$(docker inspect -f '{{.State.Status}}' "$id")" = running ]; then RUNNING+=("$id"); fi
done

final_copy() { docker exec "$HELPER" python -I /tool.py copy --final; }
if [ ${#RUNNING[@]} -gt 0 ]; then
  # Set before the pause: the services go on after PAUSE_LIMIT seconds whatever happens to this script.
  if [ "$(id -u)" = 0 ] && [ -d /run/systemd/system ]; then
    unit="dkw-backup-unpause-$$"
    systemd-run --quiet --collect --unit "$unit" --on-active="$PAUSE_LIMIT" --timer-property=AccuracySec=1s \
      "$(command -v docker)" unpause "${RUNNING[@]}" || fail "the safety timer could not be set"
    WATCHDOG="unit:$unit"
  else
    # The sleeping process must not hold the lock or this script's output.
    setsid sh -c 'sleep "$1"; shift; docker unpause "$@"' sh "$PAUSE_LIMIT" "${RUNNING[@]}" > /dev/null 2>&1 < /dev/null 9>&- &
    WATCHDOG=$!
  fi
  PAUSED=("${RUNNING[@]}")
  START=$(date +%s%N)
  docker pause "${RUNNING[@]}" > /dev/null || fail "the services could not be paused"
  final_copy || fail "the final copy failed"
  if [ -n "${DKW_BACKUP_TEST_HOLD:-}" ]; then sleep "$DKW_BACKUP_TEST_HOLD"; fi
  for id in "${RUNNING[@]}"; do
    [ "$(docker inspect -f '{{.State.Paused}}' "$id")" = true ] || fail "the pause ended too early (PAUSE_LIMIT is $PAUSE_LIMIT s): the copy is not of one moment"
  done
  unpause
  say "paused for $(awk -v a="$START" -v b="$(date +%s%N)" 'BEGIN {printf "%.1f", (b - a) / 1e9}') s"
else
  say "the services do not run: no pause needed"
  final_copy || fail "the final copy failed"
fi

for f in .env docker-compose.override.yml; do
  if [ -f "$PROJECT_DIR/$f" ]; then cp -p "$PROJECT_DIR/$f" "$STAGING/settings/$f"; fi
done

COMMIT=$(git -C "$PROJECT_DIR" rev-parse HEAD 2> /dev/null || true)
GOOD=yes
code=0
tool manifest -e "DKW_COMMIT=$COMMIT" -e "DKW_LABEL=$LABEL" || code=$?
case $code in 0) ;; 3) GOOD=no ;; *) fail "the check could not run" ;; esac

NAME="dkw-backup_$(date +%F_%H%M%S)${LABEL:+_$LABEL}"
[ $GOOD = yes ] || NAME="$NAME-FAILED-CHECK"
NAME="$NAME.tar.gz.age"
docker exec "$HELPER" tar --numeric-owner -C /staging -czf - . | age -r "$RECIPIENT" -o "$WORK_DIR/$NAME.partial" || fail "packing or encrypting failed"
mv "$WORK_DIR/$NAME.partial" "$BACKUP_DIR/.$NAME.partial"
mv "$BACKUP_DIR/.$NAME.partial" "$BACKUP_DIR/$NAME"
sync "$BACKUP_DIR/$NAME"
say "made $BACKUP_DIR/$NAME ($(stat -c %s "$BACKUP_DIR/$NAME") bytes)"

[ $GOOD = yes ] || fail "the check found problems (see the log of the backup); the copy is kept as ...-FAILED-CHECK"

# Only after a good one, so a good backup always remains. Labelled backups are removed by hand.
D='[0-9]'
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name "dkw-backup_$D$D$D$D-$D$D-${D}${D}_$D$D$D$D$D$D.tar.gz.age" -o -name 'dkw-backup_*-FAILED-CHECK.tar.gz.age' \) \
  -mtime +"$KEEP_DAYS" ! -name "$NAME" -print -delete | sed 's/^/removed /'
RESULT="backup made, $((BYTES / 1048576)) MB of data"
