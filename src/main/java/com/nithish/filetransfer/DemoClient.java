package com.nithish.filetransfer;

import com.nithish.filetransfer.tls.TlsContextFactory;
import com.nithish.filetransfer.udp.UdpTransferClient;

import javax.net.ssl.SSLContext;
import java.nio.file.Path;

/**
 * Small command-line client used by scripts/e2e-demo.sh and the README's
 * demo procedure. Not a new feature -- a thin CLI over the existing
 * TransferClient/UdpTransferClient so the demo is reproducible without
 * writing a throwaway driver class each time.
 *
 * Usage:
 *   DemoClient tcp <host> <port> <file> [chunkDelayMillis]
 *   DemoClient tls <host> <port> <file> <truststorePath> [chunkDelayMillis]   (truststore password: TLS_TRUSTSTORE_PASSWORD env var)
 *   DemoClient udp <host> <port> <file>
 *
 * chunkDelayMillis is a demo/testing knob (default 0) that slows the
 * sender down so a mid-transfer server kill is reproducible on demand.
 * The truststore password is read from the environment, never a CLI
 * argument, so it doesn't land in shell history or `ps` output.
 */
public final class DemoClient {

    public static void main(String[] args) throws Exception {
        if (args.length < 4) {
            usage();
            return;
        }
        String mode = args[0];
        String host = args[1];
        int port = Integer.parseInt(args[2]);
        Path file = Path.of(args[3]);

        switch (mode) {
            case "tcp" -> {
                long delay = args.length > 4 ? Long.parseLong(args[4]) : 0;
                TransferClient.TransferOutcome o = TransferClient.sendFileWithResume(host, port, file, 15, delay);
                System.out.println("RESULT mode=tcp success=" + o.success + " attempts=" + o.attemptsUsed + " transfer_id=" + o.transferId);
            }
            case "tls" -> {
                if (args.length < 5) { usage(); return; }
                char[] password = requirePasswordFromEnv();
                SSLContext ctx = TlsContextFactory.clientContext(Path.of(args[4]), password);
                long delay = args.length > 5 ? Long.parseLong(args[5]) : 0;
                TransferClient.TransferOutcome o = TransferClient.sendFileWithResumeTls(host, port, file, 15, delay, ctx);
                System.out.println("RESULT mode=tls success=" + o.success + " attempts=" + o.attemptsUsed + " transfer_id=" + o.transferId);
            }
            case "udp" -> {
                UdpTransferClient.Outcome o = UdpTransferClient.sendFile(host, port, file, 500, 5);
                System.out.println("RESULT mode=udp success=" + o.success + " retries=" + o.totalRetries + " transfer_id=" + o.transferId);
            }
            default -> usage();
        }
    }

    private static char[] requirePasswordFromEnv() {
        String password = System.getenv("TLS_TRUSTSTORE_PASSWORD");
        if (password == null || password.isEmpty()) {
            System.err.println("TLS_TRUSTSTORE_PASSWORD environment variable must be set for tls mode");
            System.exit(2);
        }
        return password.toCharArray();
    }

    private static void usage() {
        System.err.println("Usage:");
        System.err.println("  DemoClient tcp <host> <port> <file> [chunkDelayMillis]");
        System.err.println("  DemoClient tls <host> <port> <file> <truststorePath> [chunkDelayMillis]  (env: TLS_TRUSTSTORE_PASSWORD)");
        System.err.println("  DemoClient udp <host> <port> <file>");
    }
}
