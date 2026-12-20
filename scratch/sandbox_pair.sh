#!/usr/bin/env bash
# Runs a sandbox test (scratch/test_notebook_sandbox.py, scratch/test_sandbox_doors.py) in a throwaway studio container paired
# with a throwaway notebook-sandbox container, the same topology as docker-compose.yml:
#
#   sbxt_sandbox  the worker, with the compose service's lockdown (read-only root, cap_drop ALL + what uid switching needs,
#                 tmpfs /root and /tmp, memory/pids limits), alone with the studio on the internal network sbxt_net
#                 (alias notebook-sandbox), worker token on the volume sbxt_secret
#   sbxt_studio   runs the test file as root (the test starts its own uvicorn on :8000, alias datakilnworks-studio), a
#                 throwaway warehouse and notebooks folder (marker .throwaway), the worker token volume read-only; it also
#                 joins $DOCKER_NETWORK (default datakilnworks_default) so DuckDB can download its delta extension
#
# Usage: scratch/sandbox_pair.sh scratch/test_sandbox_doors.py [extra env NAME=value ...]
# Exit code = the test's. Everything is removed at the end (KEEP=1 keeps the containers for a look).
set -euo pipefail

TEST=${1:?usage: scratch/sandbox_pair.sh <test file> [NAME=value ...]}
shift
ROOT=$(cd "$(dirname "$0")/.." && pwd)
IMAGE=${IMAGE:-localspark-lakehouse-notebook}
OUTER=${DOCKER_NETWORK:-datakilnworks_default}
P=sbxt
WORK=$(mktemp -d "${TMPDIR:-/tmp}/sbxt.XXXXXX")
mkdir -p "$WORK/warehouse" "$WORK/notebooks"
touch "$WORK/warehouse/.throwaway"

cleanup() {
  if [ "${KEEP:-0}" = "1" ]; then
    echo "KEEP=1: containers ${P}_studio / ${P}_sandbox kept, work dir $WORK"
    return
  fi
  docker rm -f "${P}_studio" "${P}_sandbox" >/dev/null 2>&1 || true
  docker network rm "${P}_net" >/dev/null 2>&1 || true
  docker volume rm "${P}_secret" "${P}_state" >/dev/null 2>&1 || true
  # The warehouse was written as root inside the container: remove it from a container too.
  docker run --rm -v "$WORK:/w" "$IMAGE" sh -c 'rm -rf /w/* /w/.[!.]*' >/dev/null 2>&1 || true
  rmdir "$WORK" 2>/dev/null || true
}
trap cleanup EXIT
docker rm -f "${P}_studio" "${P}_sandbox" >/dev/null 2>&1 || true
docker network rm "${P}_net" >/dev/null 2>&1 || true
docker volume rm "${P}_secret" "${P}_state" >/dev/null 2>&1 || true

docker network create --internal "${P}_net" >/dev/null
docker volume create "${P}_secret" >/dev/null
docker volume create "${P}_state" >/dev/null

EXTRA_SANDBOX_MOUNTS=()
if [ -f "$ROOT/web/mlflow_shim.py" ]; then
  EXTRA_SANDBOX_MOUNTS+=(-v "$ROOT/web/mlflow_shim.py:/opt/runner/mlflow_shim.py:ro")
fi
if [ -f "$ROOT/web/kernel_model_functions.py" ]; then
  EXTRA_SANDBOX_MOUNTS+=(-v "$ROOT/web/kernel_model_functions.py:/opt/runner/kernel_model_functions.py:ro")
fi

docker run -d --name "${P}_sandbox" --network "${P}_net" --network-alias notebook-sandbox --dns-search . \
  -e SANDBOX_GATEWAY_URL=http://datakilnworks-studio:8000 -e SANDBOX_MAX_ROWS="${SANDBOX_MAX_ROWS:-1000000}" \
  -v "$ROOT/sandbox:/opt/sandbox:ro" -v "$ROOT/web/notebook_runner.py:/opt/runner/notebook_runner.py:ro" \
  "${EXTRA_SANDBOX_MOUNTS[@]}" \
  -v "${P}_secret:/run/sandbox" -v "${P}_state:/sandbox/state" \
  --tmpfs /root --tmpfs /tmp --read-only \
  --cap-drop ALL --cap-add SETUID --cap-add SETGID --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER --cap-add KILL \
  --security-opt no-new-privileges:true --memory 4g --pids-limit 1024 \
  "$IMAGE" python -m uvicorn worker:app --app-dir /opt/sandbox --host 0.0.0.0 --port 8000 >/dev/null

# The worker writes its token at start; wait for it (and for /health) before the studio needs it.
for _ in $(seq 1 60); do
  if docker exec "${P}_sandbox" python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=2)" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

ENV_ARGS=()
for kv in "$@"; do ENV_ARGS+=(-e "$kv"); done

docker create --name "${P}_studio" --network "${P}_net" --network-alias datakilnworks-studio --dns-search . \
  -e WAREHOUSE_DIR=/workspace/warehouse -e NOTEBOOKS_DIR=/workspace/notebooks \
  -e SANDBOX_URL=http://notebook-sandbox:8000 -e SANDBOX_GATEWAY_URL=http://datakilnworks-studio:8000 \
  -e PYTHONUNBUFFERED=1 "${ENV_ARGS[@]}" \
  -v "$WORK/warehouse:/workspace/warehouse" -v "$WORK/notebooks:/workspace/notebooks" \
  -v "$ROOT/web:/workspace/web:ro" -v "$ROOT/config:/workspace/config:ro" -v "$ROOT/scratch:/workspace/scratch:ro" \
  -v "$ROOT/sandbox:/workspace/sandbox:ro" -v "${P}_secret:/run/sandbox:ro" \
  -w /workspace "$IMAGE" python "/workspace/$TEST" >/dev/null
docker network connect "$OUTER" "${P}_studio"
set +e
docker start -a "${P}_studio"
rc=$?
set -e
echo "exit code: $rc"
exit $rc
