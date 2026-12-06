package com.nithish.filetransfer.benchmark;

import com.google.gson.Gson;
import com.google.protobuf.ByteString;
import com.nithish.filetransfer.ChecksumUtils;
import com.nithish.filetransfer.proto.FileChunk;

import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Locale;

/**
 * Stage 1 research artifact: JSON vs Protobuf for the exact message shape
 * this project actually sends (FileChunk: transfer_id, sequence_number,
 * data, chunk_checksum). Not a toy example -- the Protobuf side uses the
 * real generated class from transfer.proto; the JSON side is an
 * equivalent plain POJO serialized with Gson, chosen because it's the
 * one JSON library available to compile/run for real in this
 * environment (Maven Central isn't reachable here -- see the main
 * project README's environment notes).
 *
 * METHODOLOGY NOTES (read before trusting the numbers):
 * - Payload size and timing are measured directly -- these are exact,
 *   not estimated.
 * - "Memory footprint for N pending chunks" is DERIVED from the
 *   measured payload size (N * payloadSize), not independently profiled.
 *   A true per-object heap measurement would need a Java agent
 *   (java.lang.instrument.Instrumentation.getObjectSize), which is out
 *   of scope for a benchmark script; Runtime.totalMemory()/freeMemory()
 *   deltas are known to be noisy (JVM/GC-timing dependent) and were
 *   deliberately not used here to avoid reporting an imprecise number
 *   as if it were exact.
 * - Timings are averaged over many iterations after a warmup phase (to
 *   let the JIT compile hot paths), on whatever hardware this ran on --
 *   these are real measured numbers from one run, not a formal
 *   benchmarking-methodology (JMH) result, and shouldn't be read as
 *   more precise than that.
 */
public final class JsonProtobufBenchmark {

    private static final int WARMUP_ITERATIONS = 300;
    private static final int MEASURED_ITERATIONS = 2_000;
    private static final int[] CHUNK_SIZES = {1024, 16 * 1024, 64 * 1024}; // 1KB, 16KB, 64KB (matches the real DEFAULT_CHUNK_SIZE)
    private static final int PENDING_CHUNKS_FOR_MEMORY_ESTIMATE = 1000;

    /** Plain POJO mirroring FileChunk's fields exactly, for a fair field-for-field comparison. */
    static final class JsonChunk {
        String transferId;
        int sequenceNumber;
        byte[] data; // Gson's DEFAULT for byte[] is a JSON array of numbers ([1,-2,100,...]), NOT base64 -- verified directly
        String chunkChecksum;
    }

    /** Same fields, but the binary payload is base64-encoded into a string -- the encoding most real JSON APIs use for binary data. */
    static final class Base64Chunk {
        String transferId;
        int sequenceNumber;
        String data;
        String chunkChecksum;
    }

    public static void main(String[] args) throws Exception {
        Gson gson = new Gson();
        SecureRandom random = new SecureRandom();

        System.out.println("=== JSON vs Protobuf Benchmark (real data, real timing) ===");
        System.out.printf(Locale.ROOT, "warmup_iterations=%d measured_iterations=%d%n%n",
                WARMUP_ITERATIONS, MEASURED_ITERATIONS);

        StringBuilder markdown = new StringBuilder();
        markdown.append("| Chunk Size | Format | Payload Bytes | Size Overhead | Serialize (ns/op) | Deserialize (ns/op) | Est. Memory for 1000 Pending Chunks |\n");
        markdown.append("|---|---|---|---|---|---|---|\n");

        for (int chunkSize : CHUNK_SIZES) {
            byte[] data = new byte[chunkSize];
            random.nextBytes(data);
            String checksum = ChecksumUtils.sha256Hex(data); // the real hashing utility, same one the transfer protocol uses

            FileChunk protoChunk = FileChunk.newBuilder()
                    .setTransferId("benchmark-transfer-id-0000-1234")
                    .setSequenceNumber(42)
                    .setData(ByteString.copyFrom(data))
                    .setChunkChecksum(checksum)
                    .build();

            JsonChunk jsonChunk = new JsonChunk();
            jsonChunk.transferId = "benchmark-transfer-id-0000-1234";
            jsonChunk.sequenceNumber = 42;
            jsonChunk.data = data;
            jsonChunk.chunkChecksum = checksum;

            byte[] protoBytes = protoChunk.toByteArray();
            String jsonString = gson.toJson(jsonChunk);
            byte[] jsonBytes = jsonString.getBytes(StandardCharsets.UTF_8);

            Base64Chunk b64Chunk = new Base64Chunk();
            b64Chunk.transferId = "benchmark-transfer-id-0000-1234";
            b64Chunk.sequenceNumber = 42;
            b64Chunk.data = java.util.Base64.getEncoder().encodeToString(data);
            b64Chunk.chunkChecksum = checksum;
            String b64String = gson.toJson(b64Chunk);
            byte[] b64Bytes = b64String.getBytes(StandardCharsets.UTF_8);

            // --- warmup: let the JIT compile the hot serialize/deserialize paths before measuring ---
            for (int i = 0; i < WARMUP_ITERATIONS; i++) {
                protoChunk.toByteArray();
                gson.toJson(jsonChunk);
                FileChunk.parseFrom(protoBytes);
                gson.fromJson(jsonString, JsonChunk.class);
                gson.fromJson(gson.toJson(b64Chunk), Base64Chunk.class);
            }

            long protoSerNs = timeNanosPerOp(MEASURED_ITERATIONS, protoChunk::toByteArray);
            long jsonSerNs = timeNanosPerOp(MEASURED_ITERATIONS, () -> gson.toJson(jsonChunk));
            long protoDeserNs = timeNanosPerOp(MEASURED_ITERATIONS, () -> {
                try {
                    FileChunk.parseFrom(protoBytes);
                } catch (Exception e) {
                    throw new RuntimeException(e);
                }
            });
            long jsonDeserNs = timeNanosPerOp(MEASURED_ITERATIONS, () -> gson.fromJson(jsonString, JsonChunk.class));
            long b64SerNs = timeNanosPerOp(MEASURED_ITERATIONS, () -> gson.toJson(b64Chunk));
            long b64DeserNs = timeNanosPerOp(MEASURED_ITERATIONS, () -> gson.fromJson(b64String, Base64Chunk.class));
            double b64OverheadPct = ((double) (b64Bytes.length - protoBytes.length) / protoBytes.length) * 100;
            long b64MemEstimate = (long) b64Bytes.length * PENDING_CHUNKS_FOR_MEMORY_ESTIMATE;

            double overheadPct = ((double) (jsonBytes.length - protoBytes.length) / protoBytes.length) * 100;
            long protoMemEstimate = (long) protoBytes.length * PENDING_CHUNKS_FOR_MEMORY_ESTIMATE;
            long jsonMemEstimate = (long) jsonBytes.length * PENDING_CHUNKS_FOR_MEMORY_ESTIMATE;

            System.out.printf(Locale.ROOT, "--- chunk_size=%d bytes ---%n", chunkSize);
            System.out.printf(Locale.ROOT, "Protobuf: payload=%d bytes  serialize=%d ns/op  deserialize=%d ns/op%n",
                    protoBytes.length, protoSerNs, protoDeserNs);
            System.out.printf(Locale.ROOT, "JSON(number array, Gson default): payload=%d bytes  serialize=%d ns/op  deserialize=%d ns/op  (+%.1f%% size vs Protobuf)%n",
                    jsonBytes.length, jsonSerNs, jsonDeserNs, overheadPct);
            System.out.printf(Locale.ROOT, "JSON(base64 string):              payload=%d bytes  serialize=%d ns/op  deserialize=%d ns/op  (+%.1f%% size vs Protobuf)%n%n",
                    b64Bytes.length, b64SerNs, b64DeserNs, b64OverheadPct);

            markdown.append(String.format(Locale.ROOT, "| %d B | Protobuf | %d | - | %d | %d | %.2f MB |\n",
                    chunkSize, protoBytes.length, protoSerNs, protoDeserNs, protoMemEstimate / 1_000_000.0));
            markdown.append(String.format(Locale.ROOT, "| %d B | JSON (Gson default: number array) | %d | +%.1f%% | %d | %d | %.2f MB |\n",
                    chunkSize, jsonBytes.length, overheadPct, jsonSerNs, jsonDeserNs, jsonMemEstimate / 1_000_000.0));
            markdown.append(String.format(Locale.ROOT, "| %d B | JSON (base64 string) | %d | +%.1f%% | %d | %d | %.2f MB |\n",
                    chunkSize, b64Bytes.length, b64OverheadPct, b64SerNs, b64DeserNs, b64MemEstimate / 1_000_000.0));
        }

        java.nio.file.Files.writeString(java.nio.file.Path.of("docs/benchmark_results.md"),
                "# JSON vs Protobuf Benchmark Results\n\n" +
                "Generated by `JsonProtobufBenchmark.main()`. Real measured numbers from one run on this " +
                "machine -- not a formal JMH benchmark, see the class javadoc for methodology notes.\n\n" +
                markdown);
        System.out.println("Results written to docs/benchmark_results.md");
    }

    @FunctionalInterface
    private interface Op {
        void run();
    }

    private static long timeNanosPerOp(int iterations, Op op) {
        long start = System.nanoTime();
        for (int i = 0; i < iterations; i++) {
            op.run();
        }
        return (System.nanoTime() - start) / iterations;
    }
}
