#!/bin/bash
# End-to-end scenario using the real application entrypoints. Doubles as
# the README's demo procedure. Exits non-zero if any step fails.
#
# Requirements: java 17+, curl, sha256sum, keytool (ships with the JDK).
# Classpath: set APP_CP to your compiled classes + dependency jars, e.g.
#   APP_CP="target/classes:target/lib/*" ./scripts/e2e-demo.sh
# (target/lib is produced by: mvn dependency:copy-dependencies -DoutputDirectory=target/lib)

set -uo pipefail

APP_CP="${APP_CP:-target/classes:target/lib/*}"
WORK="$(mktemp -d)"
TCP_PORT=${TCP_PORT:-9801}; HTTP_PORT=${HTTP_PORT:-9802}; UDP_PORT=${UDP_PORT:-9803}; TLS_PORT=${TLS_PORT:-9843}
PASSWORD="changeit"   # throwaway dev-cert password, local demo only
FAILURES=0
SERVER_PID=""
CLIENT_PID=""

cleanup() { [ -n "$SERVER_PID" ] && kill -9 "$SERVER_PID" 2>/dev/null; [ -n "$CLIENT_PID" ] && kill -9 "$CLIENT_PID" 2>/dev/null; rm -rf "$WORK"; }
trap cleanup EXIT

check() {  # check <description> <command...>
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "PASS  $desc"; else echo "FAIL  $desc"; FAILURES=$((FAILURES+1)); fi
}

same_sha() { [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$(sha256sum "$2" | cut -d' ' -f1)" ]; }

start_server() {
  TLS_ENABLED=true TLS_PORT=$TLS_PORT TLS_KEYSTORE_PATH="$WORK/certs/server-keystore.p12" TLS_KEYSTORE_PASSWORD=$PASSWORD \
  APP_LOG_PATH="$WORK/logs/application.log" \
    java -cp "$APP_CP" com.nithish.filetransfer.TransferServer $TCP_PORT "$WORK/output" $HTTP_PORT $UDP_PORT \
    >> "$WORK/server.out" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 30); do curl -sf "http://localhost:$HTTP_PORT/health" >/dev/null 2>&1 && return 0; sleep 0.5; done
  return 1
}

client() { TLS_TRUSTSTORE_PASSWORD=$PASSWORD java -cp "$APP_CP" com.nithish.filetransfer.DemoClient "$@"; }

mkdir -p "$WORK/output" "$WORK/input" "$WORK/logs"
head -c 300000 /dev/urandom > "$WORK/input/tcp.bin"
head -c 300000 /dev/urandom > "$WORK/input/tls.bin"
head -c 50000  /dev/urandom > "$WORK/input/udp.bin"
head -c 1500000 /dev/urandom > "$WORK/input/crash.bin"

echo "== 1. Generate dev certs, start server (TCP + TLS + UDP + HTTP + FIM) =="
"$(dirname "$0")/../generate-dev-certs.sh" "$WORK/certs" >/dev/null 2>&1
check "server starts and /health responds" start_server

echo "== 2. Plain TCP transfer =="
client tcp localhost $TCP_PORT "$WORK/input/tcp.bin" >/dev/null
sleep 1
check "TCP: reconstructed file SHA-256 matches" same_sha "$WORK/input/tcp.bin" "$WORK/output/tcp.bin"

echo "== 3. TLS transfer =="
client tls localhost $TLS_PORT "$WORK/input/tls.bin" "$WORK/certs/client-truststore.p12" >/dev/null
sleep 1
check "TLS: reconstructed file SHA-256 matches" same_sha "$WORK/input/tls.bin" "$WORK/output/tls.bin"

echo "== 4. UDP transfer =="
client udp localhost $UDP_PORT "$WORK/input/udp.bin" >/dev/null
sleep 1
check "UDP: reconstructed file SHA-256 matches" same_sha "$WORK/input/udp.bin" "$WORK/output/udp.bin"

echo "== 5. HTTP API reflects the real transfers =="
TRANSFERS="$(curl -s http://localhost:$HTTP_PORT/transfers)"
check "/transfers lists the TCP transfer"  grep -q '"transport":"TCP"' <<< "$TRANSFERS"
check "/transfers lists the UDP transfer"  grep -q '"transport":"UDP"' <<< "$TRANSFERS"
check "/server reports completed transfers" bash -c "curl -s http://localhost:$HTTP_PORT/server | grep -q '\"transfers_completed\":3'"

echo "== 6. FIM: modify a monitored file, observe the event via the API =="
echo "tampered" >> "$WORK/output/tcp.bin"
sleep 2
check "/integrity/events shows FILE_MODIFIED" bash -c "curl -s 'http://localhost:$HTTP_PORT/integrity/events?type=FILE_MODIFIED' | grep -q FILE_MODIFIED"

echo "== 7. Crash recovery: kill -9 mid-transfer, restart, resume =="
client tcp localhost $TCP_PORT "$WORK/input/crash.bin" 250 > "$WORK/crash-client.out" 2>&1 &
CLIENT_PID=$!
sleep 2
kill -9 "$SERVER_PID"; SERVER_PID=""
sleep 1
check "server restarts after SIGKILL" start_server
check "/recovery reports a recovered transfer" bash -c "curl -s http://localhost:$HTTP_PORT/recovery | grep -qv '\"recovered_transfer_count\":0'"
wait "$CLIENT_PID" 2>/dev/null; CLIENT_PID=""
sleep 1
check "resumed transfer SHA-256 matches original" same_sha "$WORK/input/crash.bin" "$WORK/output/crash.bin"

echo "== 8. Structured log file was written =="
check "application.log contains transfer_completed events" grep -q transfer_completed "$WORK/logs/application.log"

echo
if [ "$FAILURES" -eq 0 ]; then echo "E2E RESULT: ALL STEPS PASSED"; else echo "E2E RESULT: $FAILURES STEP(S) FAILED"; fi
exit "$FAILURES"
