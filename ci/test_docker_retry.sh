#!/usr/bin/env bash
# Tests ci/bin/docker (the CI wrapper that retries image downloads) against a fake docker. No Docker needed.
set -uo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
wrapper="$here/bin/docker"
t="$(mktemp -d)"; trap 'rm -rf "$t"' EXIT
fails=0
ok()  { echo "[PASS] $1"; }
bad() { echo "[FAIL] $1"; fails=$((fails + 1)); }

# The fake docker: fails the first $FAKE_FAILS calls with $FAKE_ERR on stderr and exit $FAKE_CODE, then prints "ran <args>".
cat > "$t/fake" << 'EOF'
#!/usr/bin/env bash
n=$(cat "$FAKE_DIR/count" 2> /dev/null || echo 0); n=$((n + 1)); echo "$n" > "$FAKE_DIR/count"
echo "$*" >> "$FAKE_DIR/calls"
if [ "$n" -le "${FAKE_FAILS:-0}" ]; then echo "$FAKE_ERR" >&2; exit "${FAKE_CODE:-125}"; fi
echo "ran $*"
EOF
chmod +x "$t/fake"

run() {  # run <fails> <code> <err> <docker args...>: sets out, rc, calls
  local f="$1" c="$2" e="$3"; shift 3
  rm -f "$t/count" "$t/calls"
  out="$(FAKE_DIR="$t" FAKE_FAILS="$f" FAKE_CODE="$c" FAKE_ERR="$e" DOCKER_RETRY_REAL="$t/fake" DOCKER_RETRY_DELAY=0 \
         "$wrapper" "$@" 2> "$t/stderr")"; rc=$?
  calls=$(cat "$t/count" 2> /dev/null || echo 0)
}
LIMIT="docker: Error response from daemon: toomanyrequests: You have reached your unauthenticated pull rate limit."

[ -x "$wrapper" ] && ok "the wrapper exists" || { bad "the wrapper ci/bin/docker is missing"; echo "1 or more checks failed"; exit 1; }

run 2 125 "$LIMIT" run --rm alpine:3.22 true
[ "$rc" = 0 ] && [ "$calls" = 3 ] && [ "$out" = "ran run --rm alpine:3.22 true" ] && ok "docker run is retried after a rate limit" \
  || bad "docker run after a rate limit: rc=$rc calls=$calls out=$out"
grep -q toomanyrequests "$t/stderr" && ok "the refusal is still shown" || bad "the refusal was hidden"
grep -q "retrying" "$t/stderr" && ok "the retry is announced" || bad "no retry message"

run 2 1 "Error response from daemon: Head \"https://registry-1.docker.io/v2/x/manifests/1\": net/http: TLS handshake timeout" pull x:1
[ "$rc" = 0 ] && [ "$calls" = 3 ] && ok "docker pull is retried after a TLS timeout" || bad "pull after a timeout: rc=$rc calls=$calls"

run 1 1 "Error response from daemon: received unexpected HTTP status: 503 Service Unavailable" compose -p x up -d
[ "$rc" = 0 ] && [ "$calls" = 2 ] && ok "docker compose up is retried" || bad "compose up: rc=$rc calls=$calls"

run 1 1 "Error response from daemon: toomanyrequests" compose -p x --profile ldap -f a.yml up -d --wait
[ "$rc" = 0 ] && [ "$calls" = 2 ] && ok "docker compose up behind global options is retried" || bad "compose options + up: rc=$rc calls=$calls"

run 9 125 "$LIMIT" run alpine true
[ "$rc" = 125 ] && [ "$calls" = 5 ] && ok "it gives up after 5 attempts with docker's exit code" || bad "give up: rc=$rc calls=$calls"

run 1 125 "docker: Error response from daemon: Conflict. The container name \"/x\" is already in use." run --name x alpine
[ "$rc" = 125 ] && [ "$calls" = 1 ] && ok "another docker error is not retried" || bad "other error: rc=$rc calls=$calls"

run 1 1 "$LIMIT" run alpine sh -c 'echo toomanyrequests >&2; exit 1'
[ "$rc" = 1 ] && [ "$calls" = 1 ] && ok "a container that fails is not run again (exit code not 125)" || bad "container failure: rc=$rc calls=$calls"

run 1 1 "$LIMIT" exec x true
[ "$rc" = 1 ] && [ "$calls" = 1 ] && ok "docker exec is never retried" || bad "exec: rc=$rc calls=$calls"

run 1 1 "$LIMIT" compose -p x logs
[ "$rc" = 1 ] && [ "$calls" = 1 ] && ok "docker compose logs is never retried" || bad "compose logs: rc=$rc calls=$calls"

run 0 0 "" inspect -f '{{.Id}}' x
[ "$rc" = 0 ] && [ "$out" = "ran inspect -f {{.Id}} x" ] && ok "other commands pass straight through" || bad "pass-through: rc=$rc out=$out"

# Without DOCKER_RETRY_REAL it finds the real docker on PATH, never itself.
mkdir -p "$t/path"; cp "$t/fake" "$t/path/docker"; rm -f "$t/count"
out="$(PATH="$here/bin:$t/path:$PATH" FAKE_DIR="$t" docker version 2> /dev/null)"
[ "$out" = "ran version" ] && ok "it finds the real docker on PATH, after itself" || bad "PATH lookup: out=$out"

[ "$fails" = 0 ] && echo "all checks passed" || { echo "$fails check(s) failed"; exit 1; }
