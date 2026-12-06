package com.nithish.filetransfer.benchmark;

import com.nithish.filetransfer.*;
import com.nithish.filetransfer.integrity.FileIntegrityMonitor;
import com.nithish.filetransfer.tls.TlsContextFactory;
import com.nithish.filetransfer.udp.UdpTransferClient;
import com.nithish.filetransfer.udp.UdpTransferServer;

import javax.net.ssl.SSLContext;
import java.io.PrintWriter;
import java.lang.management.ManagementFactory;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/**
 * Phase 6 Part 12-14 benchmark. Every number below is measured against
 * the real running server/client classes on whatever machine this
 * actually runs on -- see the printed methodology header for that
 * machine's specs. This is NOT a formal JMH benchmark (no fork
 * isolation, no statistical rigor beyond a few repeated runs) -- treat
 * these as representative, reproducible numbers for THIS implementation
 * under THESE conditions, not universal claims about TCP vs UDP vs TLS.
 */
public final class PerformanceBenchmark {

    public static void main(String[] args) throws Exception {
        PrintWriter csv = new PrintWriter(Files.newBufferedWriter(Path.of("docs/performance_benchmark_results.csv")));
        csv.println("transport,file_size_bytes,duration_ms,throughput_mbps,retries");

        printMethodologyHeader();

        Path workDir = Files.createTempDirectory("perf-bench");
        Path outputDir = workDir.resolve("output");
        Path inputDir = workDir.resolve("input");
        Files.createDirectories(outputDir);
        Files.createDirectories(inputDir);

        // --- TCP + TLS server, same process, matching real main() shape ---
        TransferServer server = new TransferServer(0, outputDir);
        server.start();
        Path certDir = workDir.resolve("certs");
        Files.createDirectories(certDir);
        generateDevCert(certDir);
        SSLContext serverTlsContext = TlsContextFactory.serverContext(
                certDir.resolve("server-keystore.p12"), "changeit".toCharArray());
        server.startTls(0, serverTlsContext);
        UdpTransferServer udpServer = new UdpTransferServer(0, server.getProcessor());
        udpServer.start();

        int[] tcpTlsSizes = {1_000_000, 10_000_000}; // 1 MB, 10 MB
        int[] udpSizes = {100_000, 500_000}; // smaller -- UDP's 1KB stop-and-wait chunking means a 10MB file is thousands of round trips

        System.out.println("\n=== TCP ===");
        for (int size : tcpTlsSizes) {
            Path input = randomFile(inputDir, "tcp-" + size, size);
            long start = System.nanoTime();
            TransferClient.TransferOutcome outcome = TransferClient.sendFileWithResume("localhost", server.getPort(), input, 3, 0);
            long durationMs = (System.nanoTime() - start) / 1_000_000;
            report(csv, "TCP", size, durationMs, 0, outcome.success);
        }

        System.out.println("\n=== TLS ===");
        SSLContext clientTlsContext = TlsContextFactory.clientContext(
                certDir.resolve("client-truststore.p12"), "changeit".toCharArray());
        for (int size : tcpTlsSizes) {
            Path input = randomFile(inputDir, "tls-" + size, size);
            long start = System.nanoTime();
            TransferClient.TransferOutcome outcome = TransferClient.sendFileWithResumeTls(
                    "localhost", server.getTlsPort(), input, 3, 0, clientTlsContext);
            long durationMs = (System.nanoTime() - start) / 1_000_000;
            report(csv, "TLS", size, durationMs, 0, outcome.success);
        }

        System.out.println("\n=== UDP ===");
        for (int size : udpSizes) {
            Path input = randomFile(inputDir, "udp-" + size, size);
            long start = System.nanoTime();
            UdpTransferClient.Outcome outcome = UdpTransferClient.sendFile("localhost", udpServer.getPort(), input, 500, 5);
            long durationMs = (System.nanoTime() - start) / 1_000_000;
            report(csv, "UDP", size, durationMs, outcome.totalRetries, outcome.success);
        }

        udpServer.stop();
        server.stop();

        System.out.println("\n=== WAL recovery time ===");
        benchmarkWalRecovery(csv, workDir.resolve("wal-bench"));

        System.out.println("\n=== FIM baseline + scan time ===");
        benchmarkFim(csv, workDir.resolve("fim-bench"));

        csv.close();
        System.out.println("\nResults written to docs/performance_benchmark_results.csv");
    }

    private static void benchmarkWalRecovery(PrintWriter csv, Path outputDir) throws Exception {
        Files.createDirectories(outputDir);
        TransferServer server = new TransferServer(0, outputDir);
        server.start();

        // Build up a realistic WAL: several completed multi-chunk transfers.
        for (int i = 0; i < 5; i++) {
            Path input = randomFile(outputDir.getParent(), "wal-src-" + i, FileChunker.DEFAULT_CHUNK_SIZE * 4);
            TransferClient.sendFile("localhost", server.getPort(), input);
        }
        Thread.sleep(500); // let the last connection's processing settle
        server.stop();

        long start = System.nanoTime();
        TransferServer recovered = new TransferServer(0, outputDir);
        recovered.start();
        long durationMs = (System.nanoTime() - start) / 1_000_000;
        int recoveredCount = recovered.getRecoveredTransferCount();
        recovered.stop();

        System.out.printf(Locale.ROOT, "Recovered %d transfer(s) from WAL in %d ms%n", recoveredCount, durationMs);
        csv.printf(Locale.ROOT, "WAL_RECOVERY,%d,%d,,%n", recoveredCount, durationMs);
    }

    private static void benchmarkFim(PrintWriter csv, Path root) throws Exception {
        Files.createDirectories(root);
        int fileCount = 200;
        for (int i = 0; i < fileCount; i++) {
            Files.write(root.resolve("file-" + i + ".txt"), ("content " + i).repeat(50).getBytes());
        }

        long baselineStart = System.nanoTime();
        FileIntegrityMonitor fim = FileIntegrityMonitor.withFreshBaseline(root,
                root.resolve("integrity-baseline.txt"), root.resolve("integrity-events.log"),
                Set.of("transfer.wal", "integrity-baseline.txt", "integrity-events.log"));
        long baselineMs = (System.nanoTime() - baselineStart) / 1_000_000;
        System.out.printf(Locale.ROOT, "Baseline generation for %d files: %d ms%n", fileCount, baselineMs);
        csv.printf(Locale.ROOT, "FIM_BASELINE_GENERATION,%d,%d,,%n", fileCount, baselineMs);

        long startStart = System.nanoTime();
        fim.start(); // includes the reconciliation scan over the same directory
        long startMs = (System.nanoTime() - startStart) / 1_000_000;
        System.out.printf(Locale.ROOT, "start() (watch registration + reconciliation scan) for %d files: %d ms%n", fileCount, startMs);
        csv.printf(Locale.ROOT, "FIM_STARTUP_SCAN,%d,%d,,%n", fileCount, startMs);

        fim.stop();
    }

    private static void report(PrintWriter csv, String transport, long sizeBytes, long durationMs, int retries, boolean success) {
        double seconds = durationMs / 1000.0;
        double throughputMbps = seconds > 0 ? (sizeBytes * 8.0 / 1_000_000.0) / seconds : Double.POSITIVE_INFINITY;
        System.out.printf(Locale.ROOT, "%-6s size=%,10d bytes  duration=%5d ms  throughput=%8.2f Mbps  retries=%d  success=%s%n",
                transport, sizeBytes, durationMs, throughputMbps, retries, success);
        csv.printf(Locale.ROOT, "%s,%d,%d,%.2f,%d%n", transport, sizeBytes, durationMs, throughputMbps, retries);
    }

    private static Path randomFile(Path dir, String name, int size) throws Exception {
        Path file = dir.resolve(name + ".bin");
        byte[] data = new byte[size];
        new SecureRandom().nextBytes(data);
        Files.write(file, data);
        return file;
    }

    private static void generateDevCert(Path certDir) throws Exception {
        run("keytool", "-genkeypair", "-alias", "bench", "-keyalg", "RSA", "-keysize", "2048", "-validity", "1",
                "-keystore", certDir.resolve("server-keystore.p12").toString(), "-storetype", "PKCS12",
                "-storepass", "changeit", "-dname", "CN=localhost", "-ext", "SAN=dns:localhost,ip:127.0.0.1");
        run("keytool", "-exportcert", "-alias", "bench", "-keystore", certDir.resolve("server-keystore.p12").toString(),
                "-storepass", "changeit", "-file", certDir.resolve("bench.crt").toString(), "-rfc");
        run("keytool", "-importcert", "-alias", "bench", "-file", certDir.resolve("bench.crt").toString(),
                "-keystore", certDir.resolve("client-truststore.p12").toString(), "-storetype", "PKCS12",
                "-storepass", "changeit", "-noprompt");
    }

    private static void run(String... command) throws Exception {
        Process p = new ProcessBuilder(List.of(command)).redirectErrorStream(true).start();
        String output = new String(p.getInputStream().readAllBytes());
        if (!p.waitFor(30, java.util.concurrent.TimeUnit.SECONDS) || p.exitValue() != 0) {
            throw new RuntimeException("Command failed: " + String.join(" ", command) + "\n" + output);
        }
    }

    private static void printMethodologyHeader() {
        Runtime rt = Runtime.getRuntime();
        System.out.println("=== Performance Benchmark -- Methodology ===");
        System.out.println("os: " + System.getProperty("os.name") + " " + System.getProperty("os.version"));
        System.out.println("jdk: " + System.getProperty("java.version") + " (" + System.getProperty("java.vendor") + ")");
        System.out.println("cpu_cores_available: " + rt.availableProcessors());
        System.out.println("max_heap_mb: " + (rt.maxMemory() / 1_000_000));
        System.out.println("jvm_args: " + ManagementFactory.getRuntimeMXBean().getInputArguments());
        System.out.println("network: localhost (loopback) -- no real network latency/loss; see README for what this does and doesn't tell you");
        System.out.println("runs: single run per data point, not averaged across multiple forks -- see class javadoc");
    }
}
