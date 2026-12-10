# Interview Preparation

Every answer below is tied to code you can open and, where possible, to something you can run. Read `ENGINEERING_WALKTHROUGH.md` first; finding numbers (F1–F12) refer to its section 14.

## Ground rules for talking about this project honestly

- **Say what it is:** a learning project, built with AI assistance in guided phases, that you can now trace end to end. Don't claim you independently invented the WAL design or the protocol. Claim what's true: you can explain every component, you ran the crash tests, and you found and understand its flaws.
- **Say what was and wasn't verified.** Verified locally: transfers over TCP/TLS/UDP, `kill -9` recovery, FIM, the HTTP API, 64 automated tests, an end-to-end script. **Never run on AWS:** Terraform, IAM, CloudWatch, systemd, Docker, the GitHub Actions workflow, `mvn test`, and `CloudWatchMetricsPublisher` (never even compiled).
- **Volunteer the known flaws.** Interviewers trust a candidate who says "here are three real bugs I found in my own system" more than one who says it's production-ready. The best three: **F1** (a 4-byte packet kills the TCP accept thread), **F2** (a client can name its upload `transfer.wal` and destroy the WAL), **F3** (a truncated WAL tail hides later commits after restart).
- **Never say:** "crash-safe", "production-ready", "exactly-once", "UDP is reliable", "mutual TLS", "deployed on AWS", "TLS 1.3 only", "fsync before ack" for TCP.

---

## Part A — Questions and grounded answers

Each answer: **Say it** (30–60 seconds) · **Where** · **Go deeper** · **Limitation** · **Example**.

### Java and networking

**A1. Why is TCP a stream rather than a message protocol?**
- **Say it:** TCP gives you an ordered, reliable stream of bytes. It may split what I wrote into several reads, or merge several writes into one. So the receiver can't assume one `write` equals one `read`. My code adds its own message boundary: every message is a 4-byte length followed by that many bytes, and the receiver always reads exactly that many.
- **Where:** `FramingUtils.writeFrame` / `readFrame`.
- **Go deeper:** `readInt` then `readFully(new byte[length])` loops until all bytes arrive. Real bytes: `00 00 00 10 | 12 0e 0a 02 74 31 …` (length 16, then the Protobuf message).
- **Limitation:** `readFrame` trusts the length — no maximum, so a hostile 2 GB length throws `OutOfMemoryError` (F1). A truncated 1–3 byte header is also treated as a clean close.
- **Example:** `docs/experiments/frame-and-http.sh` sends `7f ff ff ff` and shows the accept thread die.

**A2. How does the code frame Protobuf messages?** — Same as A1; each frame holds one serialized `TransferMessage` (a `oneof` wrapper) so one stream can carry metadata, chunks and resume messages. UDP needs no framing because one datagram is one message. *Where:* `TransferClient.sendMetadata/sendChunk`, `TransferServer.handleConnection`. *Limitation:* no versioning or magic number in the frame header.

**A3. What happens with partial reads?** — `DataInputStream.readFully` keeps reading until it has `length` bytes or the stream ends. End-of-stream *between* frames returns `null` (normal); *inside* a payload throws `EOFException`, which the accept loop logs; committed chunks stay committed and the client can resume. *Where:* `FramingUtils.readFrame`, `TransferServer.acceptLoop`. *Limitation:* EOF inside the header looks like a clean close.

**A4. How is client/server state managed?** — The server keeps a `ConcurrentHashMap<transfer_id, TransferState>` in `TransferProcessor`, rebuilt from the WAL at startup. The client keeps almost nothing: `transfer_id` is a local variable in one method call. *Where:* `TransferProcessor.transfers`, `TransferState`. *Limitation:* resume doesn't survive a client restart; the server handles one connection at a time.

**A5. What if a client disconnects mid-transfer?** — The server gets an `IOException`, logs it, and keeps going; chunks already committed stay committed (they're in the WAL). The transfer stays registered but incomplete. On reconnect the client sends `ResumeRequest`, learns the last contiguous committed chunk, and continues. *Where:* `sendFileWithResume` retry loop, `handleResumeRequest`. *Limitation:* if it never reconnects, the FIM "known transfer" suppression for that file stays on (F11). *Example:* e2e step 7.

### Protobuf

**A6. Why Protobuf?** — A compact binary, schema-defined format with generated code, so both sides agree on field numbers and types, and binary data is a native type (no base64). For this message shape I measured it: with JSON-as-number-array it was ~3.5× larger; with base64-in-JSON the gap shrinks to ~33–36%. Speed gaps were noisy on my 1-core container. *Where:* `proto/transfer.proto`, `benchmark/JsonProtobufBenchmark`. *Limitation:* one run, no JMH; I first compared against Gson's number-array default and only later added the fairer base64 case — say so. *Example:* `docs/benchmark_results.md`.

**A7. What are serialization and deserialization?** — Turning an in-memory object into bytes (`toByteArray()`), and rebuilding the object from bytes (`parseFrom`). *Where:* `TransferClient.sendChunk` / `TransferServer.receiveChunks`. *Deeper:* generated classes come from `protoc`; malformed bytes throw `InvalidProtocolBufferException`.

**A8. How would schema evolution work?** — Add new fields with new numbers; old readers skip unknown fields; never reuse or renumber a field. I already did this: `chunk_size`(6) was added to `FileMetadata` and `transport`(7) to `WalTransferStart`. *Limitation:* an *old WAL* has no `chunk_size`, so a recovered old transfer would read `0` — I never tested replaying a pre-change WAL.

**A9. What if a receiver sees an unknown or missing field?** — Unknown fields are ignored by the parser. Missing scalars read as proto3 defaults (`""`, `0`). My code doesn't rely on defaults being "unset": `validateMetadata` rejects a blank filename and `chunk_size=0` with chunks. *Limitation:* sequence numbers and sizes inside chunks aren't bounds-checked (F12).

### WAL and recovery

**A10. Why use a WAL?** — So that "committed" survives a crash. The file bytes live in the destination file; the WAL is a durable list of *which chunks are safely written*. After a restart I replay it and know exactly where to resume instead of starting over or trusting a half-written file. *Where:* `WalWriter`, `RecoveryManager`.

**A11. At what exact point is a chunk committed?** — When its `WalChunkCommitted` record has been written and `fsync`'d, which happens *after* the chunk's data was written to the destination file and `fsync`'d. Order in `processChunk`: duplicate check → SHA-256 of chunk → write + sync data → append + sync WAL → mark in memory. *Limitation:* there is no TCP acknowledgement; only UDP sends an ACK, after these steps.

**A12. What if the server dies between the file sync and the WAL sync?** — The data is on disk but not in the WAL, so recovery treats the chunk as uncommitted. The client resends it and the server rewrites the same bytes at the same offset — idempotent. *Where:* `processChunk` steps 4–5. *Limitation:* if the crash lands *inside* the WAL record write, the tail is torn; replay stops there (correct) but the restarted writer appends after the garbage (F3, reproduced).

**A13. How does resume work?** — Reconnect, send `ResumeRequest{transfer_id}`; the server answers `last_committed_sequence` = the highest *contiguous* committed chunk (or −1 if unknown); the client sends from the next one. Duplicates are ignored. *Where:* `TransferServer.handleResumeRequest`, `TransferClient.sendFileWithResume`, `TransferState.highestContiguousCommitted`. *Limitation:* only within one client call (random UUID per call).

**A14. How are duplicate chunks handled?** — `isCommitted(seq)` on the in-memory set (rebuilt from the WAL) → return `DUPLICATE` without touching the file. On UDP the duplicate is re-ACKed, which heals lost ACKs. *Limitation:* after completion, duplicates still re-trigger the completion check (F4: counters went 1→4→7 in a test).

**A15. What would you change for stronger durability?** — fsync the parent directory when creating the WAL and destination files; truncate a bad tail on startup (fixes F3); checksum-verify the data file region, not just the WAL record; rotate/compact the WAL; consider group commit for throughput; test with fault injection (kill at every step, disk-full). *Honest framing:* it's reasonably robust to *process* death, not power loss.

**A16. Is the WAL transactional or distributed?** — No. Single file, single node, single writer, no replication, no atomic multi-record commits.

### File Integrity Monitoring

**A17. How is the trusted baseline created?** — `BaselineManager.createBaseline(root)` hashes every file (explicit "trust what's here now"); `load()` reads the persisted `path|sha256|size|time` lines and never trusts new content. New files seen at runtime are added; modified files are *not* re-baselined. After a verified transfer the baseline is set to the transfer's verified hash. *Where:* `integrity/BaselineManager`.

**A18. Why isn't a transfer checksum the same as FIM?** — Transfer checksum: "did this upload arrive intact?" once. FIM: "has this file changed since I last trusted it?" continuously. Only the hash function is shared. *Example:* the same file can pass the transfer check and later be flagged `FILE_MODIFIED`.

**A19. How do filesystem watcher events behave?** — One logical save can produce several `MODIFY` events, so I debounce 250 ms per path and hash once; deletes are immediate. `OVERFLOW` events are ignored, so a flood can lose events until the next start's reconciliation scan. A rename shows up as `FILE_DELETED` + `FILE_CREATED` **[RAN]**. *Where:* `FileIntegrityMonitor.scheduleCheck/evaluate`.

**A20. What can cause a false positive or negative?** — Positive: any legitimate edit outside a transfer. Negative: edits while a path is suppressed as "transfer active", a renamed tampered file (adopted as new), someone editing the baseline file, dropped events, and a client overwriting a file via a transfer (F2). *Don't call it an IDS.*

### UDP and TLS

**A21. How does the application add reliability to UDP?** — Stop-and-wait: send one datagram, wait for its specific ACK, retry on timeout up to a limit, and the server re-ACKs duplicates. Chunk and file checksums catch corruption; the shared WAL path makes ACKs mean "durably committed". *Where:* `UdpTransferClient.sendUntilAcked`, `UdpTransferServer.handlePacket`. *Limitation:* one packet in flight (slow), no congestion control, no sender authentication, never tested on a lossy network.

**A22. What happens if an ACK is lost?** — Server committed chunk *n* and sent `ack(n)`; it vanished. Client times out, resends chunk *n*; server sees `isCommitted(n)` → `DUPLICATE` → sends `ack(n)` again; the file isn't touched; the client continues. *Example:* `UdpTransferTest.duplicatePacket_lostAckSelfHeals`.

**A23. Why isn't a checksum enough to ensure delivery?** — A checksum detects *corruption* of what arrived; it can't tell you that something *didn't* arrive, arrived twice, or arrived out of order. Delivery needs acknowledgements, timeouts and retries (plus sequence numbers to dedupe/order).

**A24. What does TLS protect?** — Confidentiality and integrity of the bytes on the TLS port, plus authentication of the server to the client. It doesn't authenticate clients (no mTLS), doesn't protect plain TCP/UDP/HTTP, and doesn't help if the truststore is wrong. *Verified:* TLSv1.3 and TLSv1.2 both negotiate; TLSv1.1 is rejected **[RAN]**.

**A25. How does the client validate the server certificate?** — A `TrustManagerFactory` over a truststore containing exactly the certificates I trust does PKIX path validation, and I explicitly enable hostname verification (`setEndpointIdentificationAlgorithm("HTTPS")`) because a raw `SSLSocket` doesn't check the hostname by default. There's no trust-all code anywhere. *Example:* a client with the wrong truststore fails with `PKIX path validation failed` and the server logs `tls_handshake_failed` but stays up. *Limitation:* self-signed dev cert only.

### HTTP and observability

**A26. How does the API access transfer state?** — It holds references to the live `TransferServer`/`TransferProcessor` and `FileIntegrityMonitor` and reads them directly, so there's no second copy that can go stale. *Limitation:* it ignores the HTTP method (POST works), has no auth, and its counters reset on restart; `COMPLETED` means "all chunks committed", not "hash verified".

**A27. How are metrics updated?** — At the exact code points where the in-memory counters change, `TransferProcessor` also calls a `MetricsPublisher` (`TransfersStarted/Completed/Failed`, `BytesTransferred`, `TransferDurationMs`, `RecoveredTransfers`, `WALRecoveryDurationMs`, `ActiveConnections`, `IntegrityEvents`). *Limitation:* completion metrics can be over-counted (F4).

**A28. What happens if CloudWatch is unavailable?** — By default nothing uses it. With `CLOUDWATCH_ENABLED=true`, the factory tries to load the CloudWatch publisher by reflection; if that fails it logs `metrics_publisher_fallback` and uses local logging; the publisher itself catches `Throwable` on every call. *Honest caveat:* I proved the fallback (the SDK wasn't present); I never proved the real publisher compiles or works.

**A29. How do application logs differ from metrics?** — Logs are individual events with context (`transfer_completed transfer_id=… duration_ms=…`); metrics are numeric time series for dashboards and alarms. Different CloudWatch features (Logs vs Metrics), different costs.

### AWS and deployment

**A30. Why an IAM role on EC2?** — The instance gets short-lived credentials automatically, so no access keys live on disk or in code. The policy grants only `cloudwatch:PutMetricData` (limited to two namespaces) and log-writing on one log group.

**A31. What does the security group control?** — Which inbound ports are reachable and from where. Mine opens SSH (restricted CIDR) plus HTTP/TCP/TLS/UDP to the world. *Be candid:* opening the unauthenticated, plaintext HTTP API to the world is a mistake (F6).

**A32. How are logs delivered to CloudWatch?** — The app writes `application.log`; the CloudWatch Agent tails it per `cloudwatch-agent-config.json` and ships it to `/protobuf-transfer/application`. *Never run.*

**A33. Which AWS parts have actually been deployed and tested?** — **None.** Terraform parsed with `terraform-config-inspect`, JSON with `jq`, scripts with `bash -n`. Also say you found a likely dashboard/alarm dimension mismatch (F5) by reading, which is exactly the kind of bug a real deployment would expose.

---

## Part B — Ten real design decisions

Each is something the repository actually does. "Evaluated" only where evidence exists (the JSON benchmark).

| # | Decision | Problem → choice | Alternative | Trade-off | At scale |
|---|---|---|---|---|---|
| 1 | **Protobuf over JSON** | Compact typed messages with native bytes → `proto3` | JSON/base64 | Need `protoc` + schema; not human-readable. *Measured once:* base64-JSON ≈ +33% size | Add schema registry / compatibility tests |
| 2 | **Length-prefixed TCP frames** | Delimit messages in a stream → 4-byte BE length | delimiters, `writeDelimitedTo` | Simple; trusts the length (F1) | Max frame size, versioned header |
| 3 | **Fixed-size chunks written by offset** | Resume + out-of-order → `seq*chunk_size` | append-only streaming | Offset writes make duplicates idempotent; needs pre-allocation and bounds checks (F12) | Larger/adaptive chunks, parallel streams |
| 4 | **Data fsync → WAL fsync → commit** | Never claim a chunk is safe before both are durable | WAL first, replay data from WAL | Cheaper (no payload in WAL) but relies on resend; ~2 fsyncs/chunk | Group commit, batching |
| 5 | **Single append-only WAL, CRC + marker** | Detect torn/corrupt records | per-transfer files, segments | Simple; unbounded growth; tail-handling bug (F3) | Segments + checkpoints + tail truncation |
| 6 | **One committed state** (no PREPARED) | Distinguish safe vs maybe-written | two-phase records | Anything uncommitted is simply re-requested | Needed only if resending is expensive |
| 7 | **Resume from highest contiguous commit** | Avoid holes | highest sequence seen | May resend chunks above a gap; always safe | Ranges/bitmaps |
| 8 | **Stop-and-wait UDP** | Smallest correct reliability | sliding window | Easy to reason about; slow | Window + congestion control, or use QUIC |
| 9 | **TLS via JDK on a separate port** | Encrypt without changing the protocol | in-protocol crypto (rejected) | Standard, verified (hostname check on); server-auth only, dev certs | mTLS, real PKI, rotation |
| 10 | **Read-only HTTP + optional CloudWatch behind an interface** | Visibility without coupling | Spring/Actuator; direct SDK calls | Zero framework, falls back locally; unauthenticated, method-agnostic, publisher unverified | AuthN/Z, metrics registry (Micrometer/OTel) |

---

## Part C — Hands-on checkpoints

Run from the repo root after building (`protoc` + `javac` as in the README). Set once:

```bash
L=/usr/share/java
CP="target/classes:$L/protobuf.jar:$L/gson.jar"        # add the right jar paths on your machine
```

| # | Do this | Command / file | You should see | It proves |
|---|---|---|---|---|
| 1 | Find where serialization happens | `grep -rn "toByteArray()" src/main/java` | `TransferClient.sendMetadata/sendChunk`, `TransferServer.handleResumeRequest`, `UdpTransfer*`, `WalWriter` callers | Protobuf is used for network *and* WAL payloads |
| 2 | Break at the receiver | IDE breakpoints on `TransferServer.receiveChunks` and `TransferProcessor.processChunk`; run `DemoClient tcp …` | Stops once per chunk, `state.committed` grows | The loop is synchronous on the accept thread |
| 3 | Look at real bytes | `bash docs/experiments/run-all.sh` (section "Real bytes") | `00 00 00 10 12 0e 0a 02 74 31 …` and the 23-byte WAL record | Frame and WAL formats |
| 4 | Trace chunk → WAL | `od -An -tx1 -N40 <outputDir>/transfer.wal` after a transfer | `00 00 00 xx 00 … 01` records | Records are length-prefixed, CRC'd, marker-terminated |
| 5 | Kill during a transfer | `bash scripts/e2e-demo.sh` (step 7), or start the server, run `DemoClient tcp localhost <port> big.bin 250`, then `kill -9 <server pid>` and restart | `/recovery` shows a recovered transfer; resumed file hash matches | Replay + resume |
| 6 | Trigger a duplicate | `java -cp $T:$CP AuditExperiments complete-count` (via `run-all.sh`) or run `ResumeAndRecoveryTest` | Duplicate ignored; file correct; counter inflates (F4) | Idempotent writes — and where they leak |
| 7 | FIM event | `echo x >> <outputDir>/somefile; curl -s 'localhost:<http>/integrity/events?type=FILE_MODIFIED'` | A `FILE_MODIFIED` JSON entry | Baseline compare end to end |
| 8 | Call the API | `curl -s localhost:<http>/health /server /transfers /integrity/files /recovery` | JSON envelopes | Live state, read-only by design |
| 9 | Cause a UDP retry | `java -cp $CP com.nithish.filetransfer.DemoClient udp localhost 9998 <file>` with nothing listening | `UDP timeout waiting for ack … attempt 1/6` … then `UDP transfer failed: no ack for seq=-1 after 6 attempt(s)` | Timeout, bounded retries, failure |
| 10 | Valid vs invalid truststore | `./generate-dev-certs.sh A; ./generate-dev-certs.sh B`, start the server with A's keystore (`TLS_*` env vars), then `TLS_TRUSTSTORE_PASSWORD=changeit java -cp $CP …DemoClient tls localhost <tlsPort> f.bin B/client-truststore.p12` | `PKIX path validation failed`; server log `tls_handshake_failed`; `/health` still 200. With A's truststore it succeeds. | Real certificate validation |
| 11 | CloudWatch off | Run the server normally; then `CLOUDWATCH_ENABLED=true` (no AWS SDK on the classpath) | `metrics_publisher_fallback reason=…ClassNotFoundException`; transfers still work | Optional, non-fatal telemetry |
| 12 | Read the IAM policy | `jq . iam/policy.json` | Two statements | Explain each: metrics (namespace-conditioned) and logs (one group) |
| 13 | Run the suite, read a failure | `java -jar $L/junit-platform-console-standalone.jar execute -cp "target/classes:target/test-classes:$L/protobuf.jar:$L/gson.jar" --scan-classpath --details=tree` | `64 tests found / 64 successful` | Break something (e.g. flip the order in `processChunk`) and read which test fails |
| 14 | Reproduce the bugs | `bash docs/experiments/run-all.sh` | F1, F2, F3, F4 outputs | You can demonstrate each flaw |

---

## Part D — Ten-minute demo

Everything marked ▶ is scripted in `scripts/e2e-demo.sh` (13 checks, last run all PASS). AWS steps are **not** demonstrable.

1. **Start** (30 s): `./generate-dev-certs.sh ./certs`, then the server with TLS env vars (README, "Local setup"). Show the startup lines (`server_start`, `api_start`).
2. **Health** ▶: `curl localhost:8080/health`.
3. **TCP transfer + SHA-256** ▶: `DemoClient tcp localhost 9000 file`, then `sha256sum` input vs `data/file`.
4. **Status** ▶: `curl localhost:8080/transfers` — point out `"transport":"TCP"`, and note `COMPLETED` is chunk-count-based.
5. **FIM** ▶: append to a transferred file; `curl 'localhost:8080/integrity/events?type=FILE_MODIFIED'`.
6. **TLS** ▶: `DemoClient tls … <truststore>`; then repeat with the wrong truststore to show rejection.
7. **UDP** ▶: `DemoClient udp localhost 9001 file`; then with nothing listening to show retries.
8. **Crash + resume** ▶: slow transfer (`… 250`), `kill -9` the server, restart, `curl /recovery`, watch the client resume, compare hashes. Show `od` of the WAL.
9. **Logs/metrics**: `tail data/../logs/application.log` (set `APP_LOG_PATH`) — `transfer_completed duration_ms=…`, `wal_recovery`.
10. **Honest AWS slide** (1 min): "Terraform/IAM/systemd/CloudWatch config exist and parse; none was ever applied. I found a probable dimension mismatch in my own dashboard by reading. Here are three real bugs I found in my own code (F1–F3)."

Fallback if something fails live: run `bash scripts/e2e-demo.sh` and show the PASS list.
