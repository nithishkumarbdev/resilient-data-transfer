# Engineering Walkthrough

What this system **actually does**, derived from reading the code and running it. Where the code and the README disagree, this document follows the code and says so.

**Evidence labels used throughout**

| Label | Meaning |
|---|---|
| **[CODE]** | Read directly in the source during the Phase 7 review. |
| **[RAN]** | Observed by running the code in Phase 7 (`docs/experiments/`, the test suite, `scripts/e2e-demo.sh`). |
| **[EARLIER]** | A result from an earlier phase's session that was not re-run in Phase 7. |
| **[NOT TESTED]** | Implemented but never exercised. |
| **[NO AWS]** | Nothing in this project has ever been run against a real AWS account. |

Findings are numbered **F1–F12** and collected in section 14.

---

## 1. Actual architecture

```text
                          CLIENTS
        +-----------------+------------------+----------------+
        |                 |                  |                |
   HTTP (curl)       TCP  :tcpPort      TLS :TLS_PORT     UDP :udpPort
        |                 |                  |                |
        v                 v                  v                v
 ManagementApiServer   TransferServer    TransferServer   UdpTransferServer
 (JDK HttpServer)      acceptLoop#1      acceptLoop#2     receive thread
 default executor      (thread)          (thread)         (thread)
        |                 \                 /                 |
        |                  handleConnection()                  |
        |                  (same method for TCP & TLS)         |
        |                          \                           |
        |                           v                          v
        |                     +----------------------------------+
        |                     |        TransferProcessor         |  ONE shared instance
        |                     |  validateMetadata, processChunk, |
        |                     |  finalizeIfComplete              |
        |                     +----------------------------------+
        |                        |            |            |
        |                        v            v            v
        |                  WalWriter     File storage   FileIntegrityMonitor
        |                 (transfer.wal)  (output dir)   (WatchService thread +
        |                                                 debounce executor)
        |                                                      |
        +------- reads live state from the same objects -------+
                              |
                    MetricsPublisher  +  AppLog
                    Logging (default) / CloudWatch (optional, never executed)
```

Key facts, each **[CODE]**:

- There is **one** `TransferProcessor` per server process. `TransferServer` creates it in its constructor; `UdpTransferServer` and the HTTP API receive the same instance (via `server.getProcessor()` / the `TransferServer` reference).
- TLS is not a separate transport. `SSLServerSocket.accept()` returns an `SSLSocket`, which is a `java.net.Socket`, so `handleConnection(Socket)` serves both.
- The TCP and TLS listeners are **separate threads**; each handles **one connection at a time**, running the whole transfer on the accept thread (see F8).
- The WAL, the FIM baseline and the FIM event log all live **in the output directory** (`transfer.wal`, `integrity-baseline.txt`, `integrity-events.log`) next to the transferred files (see F2).

### Startup sequence (`TransferServer.main`, args `<tcpPort> <outputDir> <httpPort> <udpPort>`) **[CODE]**

1. `MetricsPublisherFactory.create()` — local logging publisher unless `CLOUDWATCH_ENABLED=true` *and* the CloudWatch class loads.
2. `FileIntegrityMonitor.withExistingBaseline(...)` then `fim.setMetricsPublisher(...)` then `fim.start()` — registers directory watches, runs a reconciliation scan, starts the watch thread.
3. `new TransferServer(tcpPort, outputDir, fim, metrics)` then `server.start()` — `TransferProcessor.initialize()` replays the WAL (`RecoveryManager.recover`), opens a `WalWriter`, then binds the TCP socket and starts the accept thread.
4. If `TLS_ENABLED=true`: reads `TLS_PORT`, `TLS_KEYSTORE_PATH`, `TLS_KEYSTORE_PASSWORD` from the environment, builds the server `SSLContext`, calls `server.startTls(...)`.
5. `UdpTransferServer(udpPort, processor).start()`.
6. `ManagementApiServer(server, fim).start(httpPort)`.
7. Registers a JVM shutdown hook (stops API, UDP, TCP/TLS+WAL+metrics, then FIM) **[RAN: verified with a real SIGTERM in Phase 6]**, then blocks forever.

Order matters for one reason: recovery (step 3) runs **before** any listener accepts a connection, so no client can race the replay.

---

## 2. Component map

| Component | Responsibility | Threading | On failure |
|---|---|---|---|
| `TransferServer` | TCP/TLS framing, connection loop, resume handshake | 1 accept thread per listener; transfer processed on it | `IOException` in a connection is logged; loop continues. **An `Error` (e.g. OOM) kills the accept thread (F1).** |
| `TransferProcessor` | Validate metadata, commit chunks, verify completed files, counters | Called from whichever thread received data | Validation failure → `IOException` to caller |
| `WalWriter` / `WalReader` | Append-only durable log / replay | `append` is `synchronized` | `IOException` propagates up; chunk not committed |
| `RecoveryManager` | Rebuild `TransferState` map from WAL | Startup only | Not handled: a corrupt entry that fails protobuf parsing would throw during startup |
| `FileIntegrityMonitor` | Baseline compare on filesystem events | watch thread + single-thread debounce scheduler | Per-event `IOException` logged, loop continues |
| `ManagementApiServer` | Read-only JSON views | JDK `HttpServer` default executor (one dispatcher thread) | 400/404/500 JSON error |
| `UdpTransferServer` | Datagram receive, ACK | One receive thread, packets handled inline | Any `Exception` per packet logged; server continues |
| `TlsContextFactory` | Build `SSLContext` from PKCS12 files | — | `IOException`/`GeneralSecurityException` at startup (fails loudly) |
| `MetricsPublisher` impls, `AppLog` | Observability | Synchronous calls on the request path | Logging/metrics failures are caught and never propagate |

---

## 3. A normal TCP transfer, step by step **[CODE]**, verified end to end **[RAN]**

### Client side — `TransferClient.sendFileWithResume(host, port, file, maxRetries, chunkDelayMillis)`

1. `transferId = UUID.randomUUID()`; `filename = file.getFileName()`; `totalSize = Files.size`.
2. `fileChecksum = ChecksumUtils.sha256Hex(Path)` — streams the file through `MessageDigest` in 8 KB reads.
3. `FileChunker.chunkFile(path, 65536)` — reads the file into a `List<byte[]>` of **all** chunks. *The whole file is held in client memory (F9).* The last chunk is `min(chunkSize, remaining)` bytes, so it can be shorter.
4. Opens a `Socket`. On the first attempt: `sendMetadata` builds a `FileMetadata` (`transfer_id, filename, total_size, total_chunks, file_checksum, chunk_size=65536`), wraps it in `TransferMessage.metadata`, and calls `FramingUtils.writeFrame`.
5. For each chunk: `sendChunk` builds a `FileChunk` (`transfer_id, sequence_number, data, chunk_checksum = sha256(data)`), wraps it in `TransferMessage.chunk`, `writeFrame`.
6. Returns `TransferOutcome(success=true)` as soon as the loop finishes and the socket is closed.

> **Important (F7):** "success" on the client means *"all bytes were written to the socket without an exception."* The TCP path has **no application-level acknowledgement**. The client never learns whether the server committed or verified anything. (`TransferClient.sendFile`, the Phase 1 method, never reads from the socket at all.)

### Framing — `FramingUtils` **[CODE]**, bytes shown **[RAN]**

TCP delivers a byte stream with no message boundaries. This repository uses **4-byte big-endian length prefix + payload** (`DataOutputStream.writeInt(len)` then `write(payload)`). Real bytes for a chunk carrying `"hi"`:

```text
protobuf bytes (16): 12 0e 0a 02 74 31 10 03 1a 02 68 69 22 02 61 62
framed on the wire (20): 00 00 00 10 | 12 0e 0a 02 74 31 10 03 1a 02 68 69 22 02 61 62
                         └ length=16 ┘ └ TransferMessage{ chunk=2 (len 14){ id="t1", seq=3, data="hi", checksum="ab" } }
```

`readFrame(DataInputStream)`:

```java
try { length = in.readInt(); } catch (EOFException e) { return null; }   // "clean end"
if (length < 0) throw new IOException("Negative frame length: " + length);
byte[] payload = new byte[length];      // <- no upper bound (F1)
in.readFully(payload);                  // throws EOFException if the stream ends mid-frame
```

What happens when:

| Situation | Behavior |
|---|---|
| A message arrives across several socket reads | `readInt`/`readFully` loop until all bytes arrive. Correct. |
| A read returns fewer bytes than asked | Same: `readFully` keeps reading. |
| Stream ends **between** frames | `readInt` throws `EOFException` → `readFrame` returns `null` → loop ends normally. |
| Stream ends **inside the 4-byte header** (1–3 bytes) | Also an `EOFException` from `readInt` → also treated as *clean end*. A truncated header is indistinguishable from a normal close. |
| Stream ends **inside the payload** | `readFully` throws `EOFException` (an `IOException`) → propagates to `acceptLoop`, logged as `error handling connection`. Committed chunks stay committed; `finalizeIfComplete` is **not** called. |
| Length prefix claims ~2 GB | `new byte[length]` → `OutOfMemoryError` → **accept thread dies (F1) [RAN]**. |
| Final chunk smaller than the rest | Fine: the server writes `data.length` bytes at `seq * chunk_size`; the file was pre-sized to `total_size`. |
| Chunk fails its checksum | `processChunk` returns `CHECKSUM_MISMATCH`; `receiveChunks` returns a failed `TransferResult` and the connection is closed. The transfer stays registered but incomplete. |

### Server side

`acceptLoop(socket, isTls)` → `handleConnection(Socket)`:

1. `FramingUtils.readFrame` → `TransferMessage.parseFrom`.
2. `hasMetadata()` → `processor.registerOrGetTransfer(metadata, "TCP")`:
   - returns the existing `TransferState` if this `transfer_id` is already known (**without comparing metadata**);
   - otherwise `validateMetadata` (non-blank name ≤255 chars with no `..`, `/`, `\`, NUL; `0 ≤ total_size ≤ 10 GB`; `total_chunks ≥ 0`; `chunk_size > 0` if there are chunks) and a resolved-path containment check;
   - creates `TransferState`, opens the destination with `RandomAccessFile(...,"rw")` and `setLength(total_size)` (**truncates an existing file of that name — F2**);
   - `fim.markTransferActive(path)`;
   - appends a `WalTransferStart` record (fsynced);
   - puts the state in the map, increments `TransfersStarted`.
3. `receiveChunks(state, in)` loops `readFrame` → `parseFrom` → `processor.processChunk(state, chunk)` (section 4) until EOF.
4. At EOF: `processor.finalizeIfComplete(state)` — if all chunks `0..total_chunks-1` are committed it SHA-256s the whole destination file and compares with `file_checksum`, then calls `fim.markTransferComplete` (updates the baseline) and increments `TransfersCompleted`/`TransfersFailed`.

If the metadata is rejected, `handleConnection` returns a failed `TransferResult` and logs `metadata_rejected`; nothing is written **[RAN: `SecurityRegressionTest`]**.

**Not validated (F12) [CODE]:** that `sequence_number < total_chunks`, that `data.length ≤ chunk_size`, or that `offset + length ≤ total_size`. A hostile client can write past the declared size or use huge sequence numbers. A negative sequence number would make `seek()` throw.

---

## 4. Protobuf

Schema: `proto/transfer.proto` (proto3). Java classes are generated into `target/generated-sources/protobuf` by `protoc` (or the Maven protobuf plugin) with `java_multiple_files = true`, package `com.nithish.filetransfer.proto`. They are **not** committed.

| Message | Fields (number) | Role |
|---|---|---|
| `FileMetadata` | `transfer_id`(1) `filename`(2) `total_size`(3) `total_chunks`(4) `file_checksum`(5) `chunk_size`(6) | Announces a transfer |
| `FileChunk` | `transfer_id`(1) `sequence_number`(2) `data`(3) `chunk_checksum`(4) | One slice |
| `ResumeRequest` | `transfer_id`(1) | "Where did I get to?" |
| `ResumeResponse` | `transfer_id`(1) `last_committed_sequence`(2) | `-1` = server has no such transfer |
| `UdpAck` | `transfer_id`(1) `sequence_number`(2) | UDP only; `-1` acknowledges metadata |
| `TransferMessage` | `oneof payload { metadata=1, chunk=2, resume_request=3, resume_response=4, ack=5 }` | The only thing ever put on the wire |
| `WalTransferStart`, `WalChunkCommitted`, `WalEntry` | internal | WAL payloads, never sent over a network |

How it works here:

- **Build:** `FileChunk.newBuilder().setTransferId(..).setSequenceNumber(..).setData(ByteString.copyFrom(bytes)).setChunkChecksum(..).build()`.
- **Serialize:** `TransferMessage.newBuilder().setChunk(chunk).build().toByteArray()`.
- **Deserialize:** `TransferMessage.parseFrom(byte[])` (TCP) or `parseFrom(ByteString.copyFrom(buf, off, len))` (UDP). Malformed bytes → `InvalidProtocolBufferException`.
- **Why framing is still needed:** Protobuf messages are not self-delimiting in a stream; the parser needs to be handed exactly one message's bytes.
- **Field numbers** are the wire identity (the hex above shows `0a`=field 1 string, `10`=field 2 varint, `1a`=field 3 bytes, `22`=field 4 string). Renaming a field is wire-compatible; changing a number or type is not.
- **Missing/unexpected values (proto3):** absent scalars read as defaults (`""`, `0`). `filename=""` is rejected by `validateMetadata`; `total_chunks=0` is a valid empty file; `chunk_size=0` with chunks is rejected. A `TransferMessage` with no `oneof` branch set has `hasMetadata()==hasChunk()==false`: the first-message check in `handleConnection` rejects it ("first message … must be metadata or resume_request"); inside `receiveChunks` it returns "expected a chunk message". Unknown fields are skipped by the parser.
- **What `chunk_checksum` protects:** TCP and TLS already detect corruption in transit, so this mostly guards against application-level bugs and against UDP's weak 16-bit checksum. It is **not** a MAC: anyone who can send a chunk can compute a matching checksum. The `file_checksum` check at completion is what catches reassembly bugs (wrong offsets, missing chunks).

**JSON vs Protobuf** — measured on this machine **[EARLIER, one run, 1 vCPU, see README]**: against Gson's *default* `byte[]` encoding (a number array) Protobuf payloads were ~3.5× smaller; against base64-in-JSON the size gap is the expected ~33–36%. Serialization-time ratios varied with chunk size (comparable at 1 KB, 10×+ at 64 KB) and are noisy. Do not generalize beyond "for this message shape, here, once."

---

## 5. The WAL

### What one record is **[CODE, bytes shown RAN]**

```text
[len:4][seq:8][payloadLen:4][payload:N][crc32:4][marker:1]      len = 8+4+N+4+1
00 00 00 13 | 00 00 00 00 00 00 00 00 | 00 00 00 02 | 68 69 | 4b 75 95 fa | 01     (payload "hi")
```

- `crc32` covers `seq + payloadLen + payload` (not the length prefix, not the marker).
- `marker = 0x01` is written last. A record counts only if it is fully present, the CRC matches, and the marker is `0x01`.
- `payload` is a serialized `WalEntry`: either `WalTransferStart` or `WalChunkCommitted(transfer_id, sequence_number, file_offset, chunk_length, chunk_checksum)`.
- **There is one WAL file for all transfers**, `<outputDir>/transfer.wal`. It is never truncated, rotated or compacted.

### What the WAL does *not* store

Chunk **bytes** (the data file is the only copy), per-transfer completion/verification status, partial-chunk progress, or anything about FIM. "Committed" means *"a `WalChunkCommitted` record for this `transfer_id`+`sequence_number` exists and parses."*

### The real commit ordering **[CODE]** — `TransferProcessor.processChunk`

```text
1. transfer_id matches this transfer?       no -> TRANSFER_ID_MISMATCH
2. state.isCommitted(seq)?                  yes -> DUPLICATE (no hashing, no write)
3. sha256(chunk.data) == chunk_checksum?    no -> CHECKSUM_MISMATCH (counts TransfersFailed)
4. RandomAccessFile.seek(seq*chunkSize); write(data); getFD().sync()      <- data durable
5. wal.append(WalChunkCommitted)  ... inside: write len,body,crc,marker; getFD().sync()   <- WAL durable
6. state.markCommitted(seq)  (in-memory)    bytesTransferred += n; metrics
7. return COMMITTED
```

There is **no ACK step on TCP**. On UDP, `UdpTransferServer` sends the `UdpAck` only after `processChunk` returns `COMMITTED` or `DUPLICATE`, i.e. after both syncs.

**What an ACK means (UDP only):** "the server has this chunk's bytes `fsync`'d in the data file **and** a `fsync`'d commit record" — subject to the OS and disk honoring `fsync`.

### Failure table (derived from the code above)

| Crash point | State on disk | What recovery does | Verified |
|---|---|---|---|
| Before step 4 | Nothing for this chunk | Chunk not in WAL → uncommitted → client resends | [CODE] |
| During step 4 (partial data write) | Torn bytes at that offset; no WAL record | Uncommitted → resent → rewritten over the torn region (writes are by absolute offset, so idempotent) | [CODE] |
| After step 4, before 5 | Full data, no WAL record | Uncommitted → resent → identical bytes rewritten | [CODE] |
| **During step 5** (partial WAL record) | Truncated tail in `transfer.wal` | Replay stops at the bad record; chunk uncommitted. **But the restarted `WalWriter` appends *after* the garbage, so later commits are invisible on the next replay — F3.** | Reader: `WalTest`; writer-after-tail: **[RAN] bug reproduced** |
| After step 5, before step 6/client learns | Full data + full WAL record | Replay counts it committed. On TCP the client resumes after it; on UDP no ACK was sent, so the client retries → `DUPLICATE` → re-ACKed | [CODE]; kill -9 flow **[RAN: e2e step 7]** |
| After the last chunk committed, before `finalizeIfComplete` | All chunks committed, file never hash-verified | Replay marks the transfer complete. Nobody re-verifies the SHA-256 until a client reconnects; the API already reports `COMPLETED` (derived from chunk count) | [CODE] |

### What `sync()` does and does not give you

`FileDescriptor.sync()` (as used on `RandomAccessFile.getFD()`) asks the OS to flush that file's data and metadata to the storage device. It does **not** fsync the *directory*, so a newly created file or WAL could in theory vanish after power loss even though its contents were synced (not handled). It cannot stop a disk with a volatile write cache from lying. `RandomAccessFile.writeInt/write` are plain unbuffered writes into the OS page cache — a record is written as several writes, which is why a torn tail is possible. The code **never** calls `FileChannel.force`; it uses `FileDescriptor.sync()`. This is crash-safe against *process* death far more than against *power* loss; do not describe it as more than that.

### Duplicates and ordering

- Duplicate = `(transfer_id, sequence_number)` already in the in-memory `TreeSet` (rebuilt from the WAL at startup). Duplicates are skipped without re-writing, so the file cannot be doubled.
- Commits can happen **out of order** (writes are by offset). The *resume point* is the highest **contiguous** committed sequence (`TransferState.highestContiguousCommitted()`), so a gap is never skipped.
- Single-writer assumption: `WalWriter.append` is `synchronized`; the data-file writes in `processChunk` are not, but the server only ever runs one connection at a time (UDP: one thread).

---

## 6. Crash recovery and resume

**Server side, at startup (`TransferProcessor.initialize`) [CODE]**

1. WAL path = `outputDir.resolve("transfer.wal")`.
2. `RecoveryManager.recover` → `WalReader.replay`: reads records in order, stops at the first one that is truncated, has a bad CRC/marker, or an inconsistent length. (It stops rather than skipping, because after a bad length there's no reliable way to find the next record.)
3. For each `WalTransferStart` it creates a `TransferState` (note: `startTimeMillis` becomes *recovery time*, so recovered transfers report a shortened `TransferDurationMs`); for each `WalChunkCommitted` it calls `markCommitted`. Orphan commits (no start) are ignored.
4. Recovered, incomplete transfers are re-registered with FIM as "active" so resumed writes don't raise violations.
5. `WalWriter` opens the same file for appending (see F3 for the truncated-tail hazard).

**Client side — `sendFileWithResume`** (per attempt):

- First attempt: send metadata, then chunks. `metadataConfirmedSent` flips to `true` as soon as the local write returns (not when the server confirms).
- Any `IOException` → log, sleep 300 ms, next attempt. Later attempts send `ResumeRequest{transfer_id}`.
- `ResumeResponse.last_committed_sequence = N ≥ 0` → resume at `N+1`. `-1` → the server never saw it; the client re-sends metadata **on the same connection** and starts from 0 (the server was fixed in Phase 4 to keep reading in this case; regression test `resumeWithUnknownTransferId_continuesOnSameConnection`).
- Chunks above a gap are re-sent too; the server skips the ones it already has.

**Scenario: chunks 0–5 committed, then `kill -9`** (this is e2e step 7 **[RAN]**):

```text
client sends 0..5 slowly -> server commits 0..5 (data fsync, WAL fsync, per chunk)
kill -9 server -> client's next write fails (IOException) -> client sleeps 300 ms, retries
server restarts -> replay -> 6 WalChunkCommitted + 1 WalTransferStart -> contiguous = 5
client reconnects: ResumeRequest(id) -> ResumeResponse(5) -> client sends chunk 6..end
EOF -> finalizeIfComplete -> sha256(file) == file_checksum -> baseline updated
```

**Edge cases that are unsupported or untested:**

- **Resume does not survive a client restart.** `transfer_id` is a fresh `UUID` on every call; nothing persists it. Resume only works inside one `sendFileWithResume` invocation. **[CODE]**
- Truncated WAL tail followed by new appends (**F3, reproduced**).
- Two clients using the same `transfer_id`, or the same id with different metadata (the second is silently attached to the first's state). **[CODE]**
- Disk full / write errors mid-transfer, WAL tampering, a deleted destination file mid-transfer. **[NOT TESTED]**
- A crash between "all chunks committed" and `finalizeIfComplete` (verification is deferred until a client reconnects).

---

## 7. File Integrity Monitoring

**Transfer verification** answers "did *this* transfer deliver the bytes the sender announced?" (per-chunk and whole-file SHA-256, once, at completion). **FIM** answers "has a monitored file changed relative to the last state I was told to trust?" (continuous, per filesystem event). They share only `ChecksumUtils.sha256Hex`.

**Mechanics [CODE]:**

- `BaselineManager` stores `path|sha256|size|lastVerifiedMillis` per line in `integrity-baseline.txt`, rewritten in full on every change. `createBaseline(root, …)` hashes everything under the root (explicit "trust what's here now"); `load()` never trusts new content.
- `IntegrityEventStore` appends `timestampMillis|type|path|oldHash|newHash|message` to `integrity-events.log`.
- Watching: JDK `WatchService`, registered recursively at start and for newly created subdirectories. `ENTRY_CREATE`/`MODIFY` → per-path debounce (**250 ms**, reset by each new event) → `evaluate` hashes the file. `ENTRY_DELETE` is handled immediately. `OVERFLOW` events are ignored.
- `evaluate`: unknown path → `FILE_CREATED` and **added to the baseline**; known path with a different hash → `FILE_MODIFIED`, baseline **not** updated; same hash → nothing.
- **Reconciliation at `start()`** walks the disk against the baseline and emits CREATED / MODIFIED / DELETED for drift while the monitor wasn't running.
- Order of operations was fixed to *update baseline, then record event* (F-race in Phase 3 testing).
- Infrastructure files (`transfer.wal`, `integrity-baseline.txt`, `integrity-events.log`) are excluded **by file name anywhere in the tree**.
- **Legitimate transfers:** `markTransferActive(path)` suppresses checks on that path; `markTransferComplete(path, verifiedHash, size)` updates the baseline to the verified hash and lifts suppression; a failed verification calls `unmarkTransferActive` and does not touch the baseline.

**Verified behaviors:** create/modify/delete/multi-file/persistence **[RAN: `FileIntegrityMonitorTest`, 10 tests]**; modify→API event **[RAN: e2e step 6]**; **rename → `FILE_DELETED` + `FILE_CREATED`** and the new name is adopted into the baseline **[RAN]**.

**False positives:** any legitimate non-transfer edit; a transfer that overwrites a previously baselined file is *not* flagged (it is "known activity"), which is a design choice, not detection.
**False negatives:** edits made during suppression (including a transfer that never completes — the suppression stays until restart/unmark); a tampered file that is renamed (adopted as new); anyone who can edit `integrity-baseline.txt`; dropped `WatchService` events (`OVERFLOW`) until the next restart; and a client that overwrites any existing output file (F2).

This is a **checksum-based change monitor**. It does not attribute changes to a user or process, it does not prevent anything, and it is not an intrusion detection system.

---

## 8. HTTP management API

`ManagementApiServer` (JDK `com.sun.net.httpserver`). Every handler reads the **same live objects** the transfer path mutates — `TransferProcessor`'s map and counters, `FileIntegrityMonitor.getBaseline()/getEventStore()` — so there is no second copy to go stale. `/transfers` and `/server` are eventually consistent only in the sense that a transfer in flight shows partial `committed_chunks`.

| Method/path | Source | Notes | Tests |
|---|---|---|---|
| `GET /health` | uptime from `processor.getStartTimeMillis()` | flat `{"status":"ok","uptime_seconds":N}` | `ManagementApiServerTest` |
| `GET /server` | counters in `TransferProcessor`/`TransferServer` | in-memory, **reset on restart**; `integrity_events` counts lines in the persisted log | same |
| `GET /transfers` | `getAllTransferStates()` | `status` is derived from committed-chunk count (`PENDING`/`TRANSFERRING`/`COMPLETED`), **not** from hash verification | same |
| `GET /transfers/{id}` | map lookup | 400 for blank/`..`/`/`/`\`/>200 chars; 404 unknown | same + traversal test |
| `GET /integrity/events[?type=]` | event log file | 400 for an unknown `type`; 500 if the log can't be read | same |
| `GET /integrity/files` | baseline snapshot | path, sha256, size | same |
| `GET /recovery` | `recoveredTransferCount`, WAL file size | count is set once at startup | same |

- **All endpoints are read-only by design — but not enforced (F6).** The handlers never check the HTTP method: `POST/PUT/DELETE /health` all return 200 **[RAN]**. Nothing mutates state through the API.
- Path-traversal protection is limited to `/transfers/{id}` (the id is only a map key, never a filesystem path). There are no file read/download endpoints. Oversized requests, concurrent load and malformed HTTP are **[NOT TESTED]**.
- No authentication, plain HTTP. If exposed (the Terraform security group opens it to `0.0.0.0/0`) it reveals filenames, sizes, hashes and integrity events to anyone.

---

## 9. UDP reliability

UDP gives you datagrams: no delivery guarantee, no ordering, no duplicate suppression, no congestion control. This project builds a minimum of reliability **above** it. **It is not TCP-equivalent.**

**Datagram:** one datagram = exactly one serialized `TransferMessage` (no length prefix needed; UDP preserves message boundaries). Server receive buffer 4096 B; client chunk size `UDP_CHUNK_SIZE = 1024` B, which serializes to ≈1.13 KB with metadata (measured 1,128 B for a 1 KB chunk in the benchmark) — under a typical 1,500 B MTU, so no IP fragmentation by design.

**Protocol is stop-and-wait (window = 1) [CODE]:**

```text
client: send FileMetadata -> wait up to timeout for UdpAck(seq=-1) -> retry up to maxRetriesPerMessage
        for each chunk i: send FileChunk(i) -> wait for UdpAck(seq=i) -> retry on timeout
server: metadata -> registerOrGetTransfer("UDP") -> ack(-1)
        chunk   -> unknown transfer: ignore (no ack)
                -> TRANSFER_ID_MISMATCH / CHECKSUM_MISMATCH: no ack  (silence == "try again")
                -> COMMITTED or DUPLICATE: ack(seq), then finalizeIfComplete
```

- **Retries:** `sendUntilAcked` makes `maxRetries+1` attempts per message; after exhaustion it throws `IOException("UDP transfer failed: no ack for seq=…")`. Stale acks for other sequence numbers are ignored. **[RAN: `UdpTransferTest`, plus the no-server exercise below]**
- **Timeout:** `DatagramSocket.setSoTimeout(timeoutMillis)`; both knobs are method parameters (the demo client uses 500 ms / 5 retries).
- **Duplicates:** re-ACKed without re-writing — which is what makes a lost ACK self-heal.
- **Out of order:** accepted in any order (offset writes); each gets its own ACK. A stop-and-wait *client* never produces reordering by itself; this was tested with a raw-socket harness.
- **WAL:** UDP calls the identical `processChunk`/`finalizeIfComplete`.

**Lost-ACK scenario:** the server commits chunk 5 and sends `ack(5)`; the datagram is lost. The client times out after `timeoutMillis` and re-sends chunk 5. The server finds `isCommitted(5)` → `DUPLICATE` → re-sends `ack(5)`; the file is not touched. The client moves to chunk 6. **[RAN: `duplicatePacket_lostAckSelfHeals`]**

**Limits:** throughput is bounded by `1 KB / RTT`; no congestion control; no authentication of the sender (any host that knows a `transfer_id` can inject chunks, and checksums are not MACs); **the UDP client has no resume API** (every `sendFile` makes a new `transfer_id`; "UDP resume" is only demonstrated by sending raw packets to a restarted server in a test); each duplicate after completion re-triggers `finalizeIfComplete` (F4); no UDP retry metric exists; real packet loss was **never** tested, only simulated on loopback.

---

## 10. TLS

- **Server:** `TlsContextFactory.serverContext(keystore, password)` loads a PKCS12 file into a `KeyManagerFactory`; `TransferServer.startTls` creates an `SSLServerSocket` on a **separate port** and runs the same accept loop, calling `startHandshake()` first. A failed handshake is logged (`tls_handshake_failed`) and that connection is dropped; the loop continues. **[RAN: 16 failed handshakes in the wrong-truststore exercise, server stayed healthy]**
- **Client:** `TlsContextFactory.clientContext(truststore, password)` uses the default `TrustManagerFactory` (PKIX) over exactly the certificates in the truststore. `sendFileWithResumeTls` additionally sets `SSLParameters.setEndpointIdentificationAlgorithm("HTTPS")` — hostname verification is **off by default** on a raw `SSLSocket`. Other code that builds its own TLS client must do the same.
- **Versions [RAN]:** the context enables **TLSv1.3 and TLSv1.2**; a client forced to TLSv1.1 is rejected. (The README's wording "requests TLSv1.3 explicitly" overstates it: 1.3 is *preferred*, 1.2 is also accepted.)
- **Authentication:** server authentication only. There is no `setNeedClientAuth`/`setWantClientAuth` anywhere → **no mutual TLS**.
- **Secrets:** server keystore password from `TLS_KEYSTORE_PASSWORD`; `DemoClient` reads `TLS_TRUSTSTORE_PASSWORD`. Nothing is hardcoded in `src/main` (the benchmark's throwaway `changeit` lives in a temp cert it generates itself). The PKCS12 key password equals the store password.
- **Dev certificate:** `generate-dev-certs.sh` makes a self-signed RSA-2048 cert, CN=localhost, SAN `localhost`+`127.0.0.1`, valid 365 days. Self-signed means trust is only as good as the truststore distribution; no revocation, no rotation.
- **Distinguish:** *encryption* (confidentiality/integrity on the wire — yes), *server authentication* (yes, with a correct truststore and hostname check), *client authentication* (no). TLS covers the TLS port only; plain TCP, UDP and the HTTP API are unencrypted.
- A stalled TLS handshake blocks that listener's single accept thread (no timeout, F8). After the handshake, any client that completes TLS can still send an oversized frame header (F1 by code inspection; **not run over TLS**).

---

## 11. Metrics and logging

`TransferProcessor` keeps its own `AtomicLong` counters (what the API shows) **and** calls the `MetricsPublisher` at the same code points. They can diverge only in that the API counters reset at restart while CloudWatch (if ever used) would accumulate.

| Metric | Updated in | Kind | Dimensions | Resets on restart | Used by |
|---|---|---|---|---|---|
| `TransfersStarted` | `registerOrGetTransfer` (new only) | counter | Transport | API: yes | API + publisher |
| `TransfersCompleted` | `finalizeIfComplete` (hash OK) | counter | Transport | API: yes | API + publisher |
| `TransfersFailed` | chunk checksum mismatch; hash mismatch | counter | Transport | API: yes | API + publisher |
| `BytesTransferred` | `processChunk` COMMITTED | counter | Transport | API: yes | API + publisher |
| `TransferDurationMs` | `finalizeIfComplete` | value | Transport | n/a | publisher only |
| `RecoveredTransfers` | `initialize()`, only if > 0 | counter | — | n/a | publisher (API shows `recovery_count`) |
| `WALRecoveryDurationMs` | `initialize()`, only if > 0 | value | — | n/a | publisher only |
| `ActiveConnections` | accept loop, on connect/disconnect | gauge | — | n/a | publisher (API: `active_connections`) |
| `IntegrityEvents` | `FileIntegrityMonitor.recordEvent` | counter | EventType | API counts the persisted log (survives restart) | API + publisher |

Caveats: `TransfersCompleted`/`TransferDurationMs` are over-counted by duplicate/resume re-finalization (F4); `TransferDurationMs` for a recovered transfer starts at recovery time.

**Layers — not interchangeable:**

- **AppLog:** key=value lines to stdout always and to `APP_LOG_PATH` if set; never throws; no rotation.
- **Application metrics:** the table above, via `MetricsPublisher`.
- **CloudWatch Agent host metrics** (CPU/mem/disk/net) and **log shipping** — configuration only.
- **CloudWatch custom metrics / alarms / dashboard** — `CloudWatchMetricsPublisher` + Terraform — **never compiled or run**.

**With CloudWatch disabled or unavailable:** `MetricsPublisherFactory` returns `LoggingMetricsPublisher` unless `CLOUDWATCH_ENABLED=true`; if the class can't load (no AWS SDK) or fails to construct, it logs `metrics_publisher_fallback` and uses local logging. **[RAN in Phase 5/6]** A transfer completes either way. Calls inside `CloudWatchMetricsPublisher` catch `Throwable`, but that class itself has **never been compiled**.

---

## 12. AWS and deployment artifacts

Nothing below has been executed against AWS **[NO AWS]**.

| Artifact | What it does | Present | Validated locally | Executed in AWS |
|---|---|---|---|---|
| `terraform/main.tf` | security group, IAM role+policy+instance profile, log group, EC2 `t3.micro` (default), 20 GB encrypted `gp3` | yes | `terraform-config-inspect` parse only | **no** |
| `terraform/dashboard.tf`, `alarms.tf` | dashboard (7 widgets), 4 alarms, SNS topic | yes | parse only | **no** |
| `iam/policy.json` / inline policy | `cloudwatch:PutMetricData` limited by namespace condition; `logs:CreateLogGroup/CreateLogStream/PutLogEvents/DescribeLogStreams` on one log group ARN | yes | `jq` syntax | **no** |
| `deploy/protobuf-transfer.service` | non-root user, `EnvironmentFile`, `Restart=on-failure`, `ProtectSystem=strict` | yes | hand-reviewed | **no** |
| `deploy/deploy.sh` | install Java, create user/dirs, copy app, optional CW agent, enable service, health check | yes | `bash -n` | **no** |
| `deploy/cloudwatch-agent-config.json` | CPU/mem/disk/diskio/net + one log file | yes | `jq` syntax | **no** |
| `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml` | container + CI | yes | YAML parse only | **no** (no Docker, no GitHub) |

Inbound ports opened by Terraform: 22 (restricted CIDR), HTTP, TCP, TLS, UDP — the last four to `0.0.0.0/0`. The app is started by systemd (`java -cp classes:lib/* …TransferServer ${TCP_PORT} …data ${HTTP_PORT} ${UDP_PORT}`), configured by the `app.env` environment file. Files, WAL, FIM baseline and event log are all under `/opt/protobuf-transfer/data`; application log under `/opt/protobuf-transfer/logs`. Resources that may incur charges: the EC2 instance, its EBS volume, a public IPv4 address, custom CloudWatch metrics (billed per distinct dimension combination), log ingestion/storage, alarms and the dashboard; SNS is negligible. Tear down with `terraform destroy`.

**Discrepancies found in the artifacts (F5, F10):**

- Dashboard widgets and the `TransfersFailed`/`IntegrityEvents` alarms reference metrics **without** (or with a different set of) dimensions than the app publishes. The publisher always adds `Environment`, plus `Transport` or `EventType`. CloudWatch keys a metric by namespace + name + *exact* dimension set, so these widgets/alarms would very likely never match any data. The `CWAgent` CPU/disk metrics similarly carry extra dimensions (`cpu`; `path`/`device`/`fstype`) that the alarms omit. *Derived from the code and CloudWatch's documented semantics; not testable here.*
- `deploy.sh` creates `/opt/protobuf-transfer/wal`, and the unit allows writing to it, but the application never uses it: the WAL is in `data/`.
- No `user_data`: Terraform creates an empty instance; the app must be copied and `deploy.sh` run by hand, and no documented command produces the `classes/` + `lib/` layout it expects (the Dockerfile does produce `lib/`).
- `application.log` is never rotated.
- On reboot, `systemctl enable` should restart the service and the WAL (on EBS) persists — **untested**.

---

## 13. Class-by-class guide

Format: *responsibility · key methods · called by → calls · important state · tests · "understand before editing".*

**`TransferServer`** (`TransferServer.java`) — TCP/TLS front end. `start`, `startTls`, `acceptLoop`, `handleConnection`, `handleResumeRequest`, `receiveChunks`, `main`. Called by `main`/tests → `FramingUtils`, `TransferProcessor`. State: sockets, accept threads, `activeConnections`, owns the `TransferProcessor`. Tests: `TransferIntegrationTest`, `ResumeAndRecoveryTest`, `TlsTransferTest`. *Know:* the whole transfer runs on the accept thread — blocking one blocks everyone, and only `IOException` is caught (F1, F8).

**`TransferClient`** (`TransferClient.java`) — `sendFile` (Phase 1, no resume, no ack read), `sendFileWithResume`, `sendFileWithResumeTls`, private `sendFileWithResume(Path,int,long,SocketSupplier)`. State: none; `transfer_id` is a local variable. *Know:* `success` ≠ server verified (F7); resume only lives for one call.

**`FramingUtils`** — `writeFrame`, `readFrame`. *Know:* no max frame size (F1); a truncated header returns `null` like a clean close.

**`FileChunker`**, **`ChecksumUtils`** — chunk list (whole file in memory, F9); SHA-256 for bytes and files (the *only* hashing code).

**`TransferProcessor`** (`TransferProcessor.java`) — the core. `registerOrGetTransfer`, `validateMetadata`, `processChunk`, `finalizeIfComplete`, `initialize`, counters. Called by TCP/TLS/UDP servers, API → `WalWriter`, `RecoveryManager`, FIM, `MetricsPublisher`. State: `transfers` (ConcurrentHashMap), `WalWriter`, atomic counters. Tests: nearly all. *Know:* the commit ordering in section 5 is the system's correctness argument — do not reorder it; `finalizeIfComplete` is **not** once-only (F4).

**`TransferState`** — per-transfer record: metadata + a `TreeSet<Integer>` of committed sequences; `highestContiguousCommitted`, `isComplete`. Methods are `synchronized`. *Know:* "complete" means all sequences committed, not "verified".

**`RecoveryManager`** — `recover(walFile, outputDir)`. *Know:* it trusts WAL contents (no re-validation of filenames).

**`WalWriter`** / **`WalReader`** / **`WalRecord`** — record format in section 5. `WalWriter` seeks to end-of-file on open and numbers records from the replayed count. Tests: `WalTest` (4). *Know:* the writer does not truncate a bad tail (F3).

**`FileIntegrityMonitor`**, **`BaselineManager`**, **`IntegrityEventStore`**, `IntegrityEvent(Type)` — section 7. Tests: `FileIntegrityMonitorTest`, `MetricsIntegrationTest`. *Know:* "update baseline before recording the event" is deliberate.

**`ManagementApiServer`**, **`JsonUtil`** — section 8 (hand-rolled JSON writer; escapes `"`, `\`, control chars). Tests: `ManagementApiServerTest`.

**`UdpTransferServer`**, **`UdpTransferClient`** — section 9. Tests: `UdpTransferTest` (8). *Know:* silence means "retry"; the server never initiates anything.

**`TlsContextFactory`** — section 10; no custom `TrustManager` exists anywhere. Tests: `TlsTransferTest` (generates real certs with `keytool` per run).

**`MetricsPublisher`**, `LoggingMetricsPublisher`, `MetricsPublisherFactory`, `CloudWatchMetricsPublisher`, **`AppLog`** — section 11. *Know:* the factory loads the CloudWatch class by reflection so the rest of the app has no AWS compile dependency; that class is uncompiled.

**`DemoClient`** — CLI over the client classes (`tcp|tls|udp`), secrets via env. **`benchmark/*`** — `JsonProtobufBenchmark`, `PerformanceBenchmark`; research artifacts, not used at runtime.

**Deployment:** `generate-dev-certs.sh`, `scripts/e2e-demo.sh`, `deploy/*`, `terraform/*`, `iam/*`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `docs/experiments/*`.

---

## 14. Verified defects and gaps (F1–F12)

| # | Severity | Finding | Evidence |
|---|---|---|---|
| **F1** | High | One 4-byte frame header (`7f ff ff ff`) makes `readFrame` throw `OutOfMemoryError`, killing the plain-TCP accept thread. Process and HTTP API stay up; later clients print `success=true` but their file never arrives. TLS shares the code (not run). | **[RAN]** `docs/experiments/frame-and-http.sh` |
| **F2** | High | Client-chosen filename can equal the server's own state files. Sending a file named `transfer.wal` destroyed the WAL (0 valid records left). `integrity-baseline.txt`/`integrity-events.log` are exposed the same way (by code). Any existing file in the output dir can be overwritten without authentication. | **[RAN]** `AuditExperiments clobber` |
| **F3** | Med-High | After a crash leaves a truncated WAL tail, the restarted `WalWriter` appends after it; the new records are invisible on the next replay. Loses recovery metadata (transfers/commits after the first restart), not file bytes. | **[RAN]** `AuditExperiments wal-tail` |
| **F4** | Medium | Completion is not once-only: duplicates after completion and resume-requests re-run `finalizeIfComplete` (re-hash, counters 1→4→7, FIM baseline rewrite). The code comment saying "exactly once" is wrong. | **[RAN]** `AuditExperiments complete-count` |
| **F5** | Medium | Terraform dashboard/alarms use metric dimension sets that don't match what the app/agent publish. | **[CODE]**; AWS-unverified |
| **F6** | Medium | API ignores HTTP methods; plain HTTP, unauthenticated; opened to the internet by the security group. | **[RAN]** method test; **[CODE]** SG |
| **F7** | Medium | TCP has no application-level ACK; client "success" only means bytes were written. | **[CODE]** |
| **F8** | Low-Med | No socket timeouts on TCP/TLS (server or client); a stalled client or TLS handshake blocks the single accept thread; one connection at a time. | **[CODE]** |
| **F9** | Low | `FileChunker` loads the entire file into client memory despite the "no whole-file read" framing; the server's 10 GB limit isn't reachable by this client. | **[CODE]** |
| **F10** | Low | Misc: unused `wal/` deploy dir; TLS 1.2 also enabled; recovered `TransferDurationMs` measured from restart; API `COMPLETED` is chunk-count-based; resume doesn't survive client restart; UDP has no resume API; no directory fsync; WAL never compacted; FIM adopts renamed files; same-`transfer_id` metadata not compared. | **[CODE]/[RAN]** as noted |
| **F11** | Info | FIM suppression persists for transfers that never complete. | **[CODE]** |
| **F12** | Medium | Chunk `sequence_number`, size and offset are not bounds-checked against the declared metadata. | **[CODE]** |

None of F1–F12 were fixed in Phase 7 (this phase changes documentation only). F1, F2, F3 and F12 are real bugs and the first things to fix if this code were to be used for anything beyond learning.
