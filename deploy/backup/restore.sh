#!/usr/bin/env bash
# Opens a backup of backup.sh in a NEW folder and checks it; never touches a running deployment. See README.md in this folder.
#   restore.sh FILE.tar.gz.age PRIVATE-KEY-FILE NEW-FOLDER [--try]    --try also starts a studio on a copy of it, without network
#   restore.sh --verify FOLDER                                        checks a folder that was restored before
# Needs Docker, the studio image and age. Run it where the private key is, not on the server.
set -euo pipefail
umask 077
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
IMAGE=${DKW_IMAGE:-localspark-lakehouse-notebook}
usage() { sed -n '2,5s/^# \{0,1\}//p' "$0" >&2; exit 2; }
die() { echo "restore failed: $*" >&2; exit 1; }

RIGHTS=(--network none --cap-drop ALL --cap-add DAC_OVERRIDE --cap-add CHOWN --cap-add FOWNER --cap-add FSETID --security-opt no-new-privileges)
verify() { docker run --rm "${RIGHTS[@]}" -v "$1:/backup:ro" -v "$HERE/backup_tool.py:/tool.py:ro" --entrypoint python "$IMAGE" -I /tool.py verify /backup; }
# Files of a backup belong to other users: removed from a container.
remove() {
  docker run --rm --network none --entrypoint find -v "$1:/gone" "$IMAGE" /gone -mindepth 1 -delete > /dev/null && rmdir "$1"
}

if [ "${1:-}" = --verify ]; then
  [ $# -eq 2 ] && [ -d "$2" ] || usage
  verify "$(realpath "$2")" || die "this folder is not what was backed up"
  exit 0
fi

TRY=no
if [ "${4:-}" = --try ]; then TRY=yes; elif [ $# -ne 3 ]; then usage; fi
FILE=$1 KEY=$2 TARGET=$(realpath -m "$3")
[ -f "$FILE" ] && [ -f "$KEY" ] || usage
for t in docker age; do command -v "$t" > /dev/null || die "$t is not installed"; done
docker image inspect "$IMAGE" > /dev/null 2>&1 || die "no image $IMAGE here (docker compose build)"
[ ! -e "$TARGET" ] || rmdir "$TARGET" 2> /dev/null || die "$TARGET exists and is not an empty folder"
mkdir -p "$TARGET"

if ! age -d -i "$KEY" "$FILE" | docker run --rm -i "${RIGHTS[@]}" -v "$TARGET:/backup" --entrypoint tar "$IMAGE" --numeric-owner -xzpf - -C /backup; then
  remove "$TARGET" || echo "remove $TARGET yourself" >&2
  die "the file cannot be opened: wrong key, or damaged"
fi
verify "$TARGET" || die "the backup does not pass its check; what could be read is in $TARGET"
echo "restored to $TARGET"
[ $TRY = yes ] || exit 0

COPY="$TARGET.try-$$"
NAME="dkw-restore-try-$$"
mkdir "$COPY"
done_trying() { docker rm -f "$NAME" > /dev/null 2>&1 || true; remove "$COPY" || echo "remove $COPY yourself" >&2; }
trap done_trying EXIT
trap 'exit 130' INT TERM HUP
docker run --rm "${RIGHTS[@]}" -v "$TARGET/data:/from:ro" -v "$COPY:/to" --entrypoint cp "$IMAGE" -a /from/. /to/ || die "no room for a trial copy?"
# Asked from a container: the folders belong to root, a normal user cannot look into them from here.
FACTS=$(docker run --rm "${RIGHTS[@]}" -v "$TARGET:/backup:ro" --entrypoint python "$IMAGE" -I -c '
import json, os
print(json.load(open("/backup/manifest.json"))["accounts"])
for name in ("warehouse", "notebooks", "dbt_project", "secrets", "secrets/accounts", "compute-secrets", "portal-state"):
    if os.path.isdir("/backup/data/" + name):
        print(name)') || die "the manifest cannot be read"
WANT=$(head -1 <<< "$FACTS")
has() { grep -qx "$1" <<< "$FACTS"; }

# No network at all: no mail, stream, job or Git sync of the restored studio can reach anything.
MOUNTS=()
for name in warehouse notebooks dbt_project secrets compute-secrets portal-state; do
  if has "$name"; then MOUNTS+=(-v "$COPY/$name:/workspace/$name"); fi
done
ENVS=(-e WAREHOUSE_DIR=/workspace/warehouse)
if has secrets; then ENVS+=(-e DKW_SECRETS_DIR=/workspace/secrets); fi
if has secrets/accounts; then ENVS+=(-e DKW_ACCOUNTS_DIR=/workspace/secrets/accounts); fi
if has compute-secrets; then ENVS+=(-e DKW_COMPUTE_SECRETS_DIR=/workspace/compute-secrets); fi
if has portal-state; then ENVS+=(-e DKW_PORTAL_STATE_DIR=/workspace/portal-state); fi
REPO=$(cd "$HERE/../.." && pwd)
docker run -d --name "$NAME" --label dkw.restore-try=1 --label com.docker.compose.project= --label com.docker.compose.service= --network none "${MOUNTS[@]}" "${ENVS[@]}" -v "$REPO/web:/workspace/web:ro" -v "$REPO/docs:/workspace/docs:ro" \
  "$IMAGE" sh -c 'umask 002; python -m web.init && exec python -m uvicorn web.app:app --host 127.0.0.1 --port 8000 --no-proxy-headers' > /dev/null
PROBE='
import sys, urllib.request
sys.path.insert(0, "/workspace")
if urllib.request.urlopen("http://127.0.0.1:8000/readyz", timeout=5).status != 200:
    sys.exit(1)
from web import auth
print(len(auth.list_users(include_deleted=True)))'
for _ in $(seq 60); do
  if HAVE=$(docker exec "$NAME" python -c "$PROBE" 2> /dev/null | tail -1) && [ -n "$HAVE" ]; then
    [ "$HAVE" = "$WANT" ] || die "the studio sees $HAVE account(s), the backup has $WANT"
    echo "the studio starts on this backup: $HAVE account(s)"
    exit 0
  fi
  [ "$(docker inspect -f '{{.State.Running}}' "$NAME")" = true ] || break
  sleep 3
done
docker logs --tail 40 "$NAME" >&2
die "the studio does not start on this backup"
