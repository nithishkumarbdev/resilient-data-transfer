# Validation Evidence

What has actually been verified, by what, and how recently. This supersedes the status table in earlier summaries wherever they differ.

## How to read this

| Label | Meaning |
|---|---|
| **RAN (P7)** | Executed during the Phase 7 review, with output observed. Commands are given. |
| **EARLIER** | Observed in an earlier phase's session; **not re-run in Phase 7**. Treat as unverified-by-me today. |
| **CODE** | Established by reading the source only. |
| **NOT RUN** | Written but never executed. |

Existence of a test file is not evidence that it passes; the pass/fail column below comes from runs.

## 1. Test-suite evidence

`@Test` methods in `src/test`: **64** (counted by `grep -r '@Test' src/test | wc -l`). Runner: JUnit Platform console launcher on `javac`-compiled classes. **Maven (`mvn test`) has never been run.**

| Test class | Tests | Covers |
|---|---:|---|
| `TransferIntegrationTest` | 6 | TCP: small/binary/multi-chunk/empty file, corrupted chunk, end-to-end SHA-256 |
| `WalTest` | 4 | WAL: missing file, round trip, truncated tail (*reader*), corrupted record |
| `ResumeAndRecoveryTest` | 4 | fresh start, duplicate chunk, resume after *graceful* restart, unknown-id resume |
| `FileIntegrityMonitorTest` | 10 | baseline, unchanged, modify, delete, create, hash change, transfer suppression, persistence ×2, multi-file |
| `ManagementApiServerTest` | 8 | all endpoints, 404/400, traversal, type filter |
| `UdpTransferTest` | 8 | normal, multi-chunk, bad checksum, duplicate/lost ACK, timeout+exhaustion, out-of-order, WAL recovery (raw-socket), API transport field |
| `TlsTransferTest` | 10 | TLS transfer, plain alongside, multi-chunk, resume after restart, untrusted cert, hostname mismatch, bad password, missing keystore, API alongside, UDP alongside |
| `MetricsIntegrationTest` | 4 | real transfer/failure/restart/FIM violation drive the metric calls |
| `MetricsPublisherFactoryTest` | 2 | default local publisher; safe to use |
| `AppLogTest` | 3 | never throws, line format, levels |
| `SecurityRegressionTest` | 5 | path traversal, `..`, slash, zero chunk_size, legitimate name |
| **Total** | **64** | |

| Run | Result | Time | Status |
|---|---|---|---|
| Full suite ×2 (earlier container, Phase 7) | 64 found / 0 skipped / **64 passed / 0 failed** each | 18.6 s, 18.3 s | RAN (P7) |
| Full suite ×2 (this container, Phase 7) | 64 found / 0 skipped / **64 passed / 0 failed** each | 20.0 s, 20.6 s | RAN (P7) |
| Phase 6 history | 17 full runs: 16 clean, **1 run had one failing test that was never identified**; 14 reruns afterward were clean | ~18 s | EARLIER |

The suite has repeatedly shown timing sensitivity (tests that poll for server-side completion, on a small container). Every case that was identified was fixed, but one wasn't. Do not describe the suite as perfectly deterministic.

**What the suite does *not* cover** (confirmed by reading it): a *kill -9* inside any JUnit test (they use graceful `stop()`/`start()`); the WAL *writer* after a truncated tail; disk/write errors; a deleted destination file; FIM rename and rapid-modification storms; oversized or concurrent HTTP; real UDP packet loss; any real AWS behavior.

## 2. End-to-end evidence

`scripts/e2e-demo.sh` against the real `TransferServer.main` with TCP+TLS+UDP+HTTP+FIM and a real `kill -9`:

| Step | Result (RAN P7, ×2: once in each container) |
|---|---|
| server starts, `/health` responds | PASS |
| TCP / TLS / UDP transfer, SHA-256 of reconstructed file matches | PASS ×3 |
| `/transfers` shows `TCP` and `UDP`; `/server` shows 3 completed | PASS ×3 |
| modify a transferred file → `/integrity/events?type=FILE_MODIFIED` | PASS |
| slow transfer, `kill -9` server, restart | PASS |
| `/recovery` reports a recovered transfer | PASS |
| client resumes; final SHA-256 matches original | PASS |
| `application.log` contains `transfer_completed` | PASS |
| **Total** | **13/13 PASS, "ALL STEPS PASSED"** |

Command: `APP_CP="target/classes:$JAVA_LIBS/protobuf.jar:$JAVA_LIBS/gson.jar" bash scripts/e2e-demo.sh`

## 3. Capability matrix

| Capability | Test type | Evidence | Status |
|---|---|---|---|
| Protobuf transfer + framing | unit/integration, e2e | `TransferIntegrationTest`; e2e steps 2–4; byte dump in `docs/experiments` | **PASS** (RAN P7) |
| TCP transfer | integration, e2e | as above | **PASS** |
| WAL write / replay / CRC / truncated tail (reader) | unit | `WalTest` | **PASS** |
| WAL writer after a truncated tail | experiment | `AuditExperiments wal-tail`: new records invisible on next replay | **FAIL — defect F3** (RAN P7) |
| Crash recovery, real `SIGKILL` + resume | process e2e | e2e steps 7 (kill -9 of the server process) | **PASS** (RAN P7) |
| Resume after graceful restart | integration | `ResumeAndRecoveryTest`, `TlsTransferTest` | **PASS** |
| TLS + `SIGKILL` + resume | manual | one real run in the Phase 4 session | EARLIER (not re-run) |
| Duplicate chunks / idempotent write | integration | `duplicateChunk_isIgnoredIdempotently`, `UdpTransferTest` | **PASS** |
| Completion counted once | experiment | counter 1 → 4 → 7 | **FAIL — defect F4** (RAN P7) |
| FIM create/modify/delete/persistence | integration, e2e | `FileIntegrityMonitorTest`; e2e step 6 | **PASS** |
| FIM rename | experiment | `FILE_DELETED` + `FILE_CREATED` (new name adopted) | RAN P7 (behavior, not a pass/fail) |
| FIM rapid-modification storms, OVERFLOW | — | — | **NOT TESTED** |
| HTTP API (7 endpoints, 400/404) | integration, e2e | `ManagementApiServerTest`; e2e step 5 | **PASS** |
| HTTP method enforcement | experiment | POST/PUT/DELETE → 200 | **FAIL — defect F6** (RAN P7) |
| HTTP oversized/concurrent/malformed | — | — | **NOT TESTED** |
| UDP ACK/retry/duplicate/out-of-order/checksum | integration | `UdpTransferTest`; e2e step 4 | **PASS** (loopback, simulated faults) |
| UDP on a real lossy network | — | — | **NOT TESTED** |
| UDP client-side resume | — | no such feature in the code | **NOT IMPLEMENTED** |
| TLS handshake/cert/hostname checks | integration | `TlsTransferTest`; wrong-truststore exercise (`PKIX path validation failed`, 16 logged handshake failures, server healthy) | **PASS** (RAN P7) |
| TLS protocol versions | experiment | TLSv1.3 ✓, TLSv1.2 ✓, TLSv1.1 ✗ | RAN P7 |
| Mutual TLS | — | no client-auth setting in code | **NOT IMPLEMENTED** |
| Metrics wiring (local) | integration | `MetricsIntegrationTest`, `MetricsPublisherFactoryTest` | **PASS** |
| CloudWatch fallback | process | `CLOUDWATCH_ENABLED=true` → `metrics_publisher_fallback … ClassNotFoundException` | **PASS** (RAN P7) |
| Path traversal / metadata validation | integration | `SecurityRegressionTest` | **PASS** |
| Filename equal to a server state file | experiment | WAL destroyed | **FAIL — defect F2** (RAN P7) |
| Unbounded frame length | process experiment | accept thread dies; later transfers silently lost | **FAIL — defect F1** (RAN P7) |
| Chunk bounds checks | — | absent (CODE) | **FAIL — defect F12** (CODE) |
| Graceful SIGTERM shutdown | manual | real SIGTERM, ordered shutdown log lines | EARLIER (Phase 6) |
| JSON vs Protobuf, TCP/TLS/UDP, WAL/FIM benchmarks | benchmark | `docs/*benchmark*` | EARLIER (Phase 6; not re-run) |
| `mvn test` / Maven build | — | Maven Central unreachable in the dev environment | **NOT RUN** |
| Docker build / compose | — | no Docker daemon | **NOT RUN** (implemented) |
| GitHub Actions CI | — | YAML parses only | **NOT RUN** (implemented) |
| Terraform / IAM / systemd / deploy.sh | static checks only | `terraform-config-inspect` parse; `jq`; `bash -n` | **IMPLEMENTED / NOT EXECUTED** |
| CloudWatch Agent, dashboard, alarms | — | config only; probable dimension mismatch (F5, CODE) | **IMPLEMENTED / NOT EXECUTED** |
| `CloudWatchMetricsPublisher` | — | never compiled | **IMPLEMENTED / NOT EXECUTED** |

### AWS-tested vs locally tested

**Tested on real AWS: nothing.** No AWS credentials, CLI or network path existed in the development environment. Everything labeled PASS above ran on a local container. AWS-related artifacts were checked only for syntax/structure.

## 4. Audit experiments (Phase 7)

Reproduce all with `bash docs/experiments/run-all.sh` (needs compiled `target/classes`, `keytool`, `curl`). Neither the experiments nor this phase changed any application code.

| Experiment | Observed output (RAN P7, reproduced in a second container) |
|---|---|
| F3 truncated tail + new appends | `after crash mid-append, replay sees: [rec-A, rec-B]` → `after restart + 2 new durable appends, sees: [rec-A, rec-B]` |
| F2 file named `transfer.wal` | WAL 276 B after one transfer → 560 B after the attack → `valid WAL records remaining on replay: 0` |
| TLS versions | defaults `[TLSv1.3, TLSv1.2]`; forced 1.3 OK, forced 1.2 OK, forced 1.1 `REJECTED (SSLHandshakeException)` |
| FIM rename | `FILE_DELETED orig.txt`, `FILE_CREATED renamed.txt` |
| F4 completion counter | `1` after one UDP transfer → `4` after 3 duplicate datagrams → `7` after 3 TCP resume-requests |
| Real bytes | `00 00 00 10 12 0e 0a 02 74 31 10 03 1a 02 68 69 22 02 61 62`; WAL record `00 00 00 13 … 4b 75 95 fa 01` |
| HTTP methods | GET/POST/DELETE/PUT `/health` all 200 |
| F1 frame length (`-Xmx256m` real server) | legit transfer before: intact; after one `7f ff ff ff` header: process alive, `/health` 200, `OutOfMemoryError: Requested array size exceeds VM limit` in `transfer-server-accept`, next client prints `success=true`, **file never arrives** |

## 5. Claims in the repository that were found incorrect or overstated

| Where | Claim | Reality | Action |
|---|---|---|---|
| README (Phase 2 section and overview diagram) | "A chunk is acknowledged only after its bytes are fsynced…" / "fsync before ack" | The TCP path has **no acknowledgement**. Only UDP ACKs. | README corrected in Phase 7 |
| README (Phase 4 TLS) | "`TlsContextFactory.PROTOCOL = "TLSv1.3"` requests this explicitly" | Context also accepts TLSv1.2 | README corrected |
| `TransferProcessor.finalizeIfComplete` comment | "exactly once" | Re-runs on duplicates/resumes (F4) | Left unchanged (no code edits in Phase 7); listed here |
| `FileChunker` javadoc | "We never read a whole file into memory" | `chunkFile` returns every chunk in a `List` | Listed here (F9) |
| README / `ManagementApiServer` javadoc | "read-only" | True of behavior; **not enforced** by method checks (F6) | README clarified |
| `deploy.sh`, systemd unit | a `wal/` directory is part of the layout | App writes the WAL to `data/transfer.wal` | Listed here |
| Terraform dashboard/alarms | would display app/agent metrics | Dimension sets don't match what is published (F5, CODE) | Listed here |
| README (Phase 4 UDP) | UDP transfer "recovered … from the WAL" | True for a restarted *server* fed by raw packets in a test; **the UDP client has no resume** | README clarified |

## 6. Known gaps

Defects F1, F2, F3, F4, F5, F6, F12 above; no per-connection or read timeouts (F8); resume doesn't survive a client restart; no authentication anywhere except TLS server authentication; Maven/Docker/CI/AWS paths unexecuted; only one run per benchmark data point; one unexplained flaky test run in Phase 6.

## 7. Commands used in Phase 7

```bash
# build
protoc --proto_path=proto --java_out=target/generated-sources/protobuf proto/transfer.proto
find src/main/java target/generated-sources/protobuf -name '*.java' | grep -v CloudWatchMetricsPublisher > sources.txt
javac -cp $L/protobuf.jar:$L/gson.jar -d target/classes @sources.txt
# tests
javac -cp "<classes + junit jars>" -d target/test-classes $(find src/test/java -name '*.java')
java -jar $L/junit-platform-console-standalone.jar execute -cp "target/classes:target/test-classes:$L/protobuf.jar:$L/gson.jar" --scan-classpath
# end to end, experiments
APP_CP="…" bash scripts/e2e-demo.sh
bash docs/experiments/run-all.sh
# static inspection
grep -rn "setSoTimeout\|setNeedClientAuth\|getRequestMethod" src/main; grep -c '@Test' src/test/**/*.java
CLOUDWATCH_ENABLED=true java -cp … TransferServer 9951 <dir> 9952 9953   # fallback line
```
