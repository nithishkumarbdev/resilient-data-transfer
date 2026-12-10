#!/bin/bash
# Reproduces the Phase 7 audit findings. Requires: compiled target/classes, jars in $JAVA_LIBS, keytool, curl.
REPO="$(cd "$(dirname "$0")/../.." && pwd)"; L="${JAVA_LIBS:-/usr/share/java}"
CP="$REPO/target/classes:$L/protobuf.jar:$L/gson.jar"
T=$(mktemp -d); javac -cp "$CP" -d "$T" "$REPO"/docs/experiments/AuditExperiments.java || exit 1
"$REPO/generate-dev-certs.sh" "$T/certs" >/dev/null 2>&1
QUIET='^20|^TCP connection|^UDP server|^Transfer |^Chunk |^Duplicate|^FIM |^Known transfer|^Baseline updated|^File |^TLS receiver|^Connection from'
run() { echo; echo "=== $1 ==="; shift; java "$@" 2>&1 | grep -Ev "$QUIET"; }
run "F3  truncated WAL tail, then the server keeps appending" -cp "$T:$CP" AuditExperiments wal-tail
run "F2  client names its upload 'transfer.wal'"               -cp "$T:$CP" AuditExperiments clobber
run "TLS versions the server accepts"                          -Dcerts="$T/certs" -cp "$T:$CP" AuditExperiments tls
run "FIM behaviour on rename"                                  -cp "$T:$CP" AuditExperiments fim-rename
run "F4  'exactly once' completion?"                           -cp "$T:$CP" AuditExperiments complete-count
run "Real bytes: framed message + WAL record"                  -cp "$T:$CP" AuditExperiments hexdump
echo; echo "=== F1 + F6  frame-length DoS and HTTP methods (real server process) ==="; bash "$REPO/docs/experiments/frame-and-http.sh" "$CP"
rm -rf "$T"
