import com.nithish.filetransfer.*;
import com.nithish.filetransfer.integrity.*;
import com.nithish.filetransfer.proto.*;
import com.nithish.filetransfer.tls.*;
import com.nithish.filetransfer.udp.*;
import com.nithish.filetransfer.wal.*;
import com.google.protobuf.ByteString;
import javax.net.ssl.*;
import java.io.*;
import java.net.*;
import java.nio.file.*;
import java.util.*;

/** Phase 7 audit experiments. Run via docs/experiments/run-all.sh. Not part of the Maven build; changes no application code. */
public class AuditExperiments {
    public static void main(String[] a) throws Exception {
        switch (a[0]) {
            case "wal-tail" -> walTail();
            case "clobber" -> clobber();
            case "tls" -> tls();
            case "fim-rename" -> fimRename();
            case "complete-count" -> completeCount();
            case "hexdump" -> hexdump();
        }
        System.exit(0);
    }

    // F3: a crash leaves a truncated WAL tail; the restarted server keeps appending. Are the new records visible on the next replay?
    static void walTail() throws Exception {
        Path wal = Files.createTempFile("exp", ".wal"); Files.delete(wal);
        try (WalWriter w = new WalWriter(wal, WalWriter.FlushPolicy.EVERY_RECORD)) {
            w.append("rec-A".getBytes()); w.append("rec-B".getBytes()); w.append("rec-C-will-be-truncated".getBytes());
        }
        try (RandomAccessFile raf = new RandomAccessFile(wal.toFile(), "rw")) { raf.setLength(raf.length() - 6); }
        System.out.println("after crash mid-append, replay sees:         " + names(WalReader.replay(wal)));
        try (WalWriter w = new WalWriter(wal, WalWriter.FlushPolicy.EVERY_RECORD)) {
            w.append("rec-D-after-restart".getBytes()); w.append("rec-E-after-restart".getBytes());
        }
        System.out.println("after restart + 2 new durable appends, sees: " + names(WalReader.replay(wal)));
    }
    static List<String> names(List<WalRecord> rs) { List<String> l = new ArrayList<>(); for (WalRecord r : rs) l.add(new String(r.payload)); return l; }

    // F2: can a client name its upload after the server's own WAL file?
    static void clobber() throws Exception {
        Path out = Files.createTempDirectory("exp-out"), in = Files.createTempDirectory("exp-in");
        TransferServer s = new TransferServer(0, out); s.start();
        Path real = in.resolve("a.txt"); Files.writeString(real, "legit file");
        TransferClient.sendFile("localhost", s.getPort(), real); Thread.sleep(600);
        System.out.println("WAL size after one legit transfer:                       " + Files.size(out.resolve("transfer.wal")));
        Path evil = Files.createDirectories(in.resolve("sub")).resolve("transfer.wal");
        Files.writeString(evil, "attacker bytes that are not a WAL");
        TransferClient.sendFile("localhost", s.getPort(), evil); Thread.sleep(900);
        System.out.println("WAL size after a client sends a file NAMED transfer.wal: " + Files.size(out.resolve("transfer.wal")));
        s.stop();
        System.out.println("valid WAL records remaining on replay:                   " + WalReader.replay(out.resolve("transfer.wal")).size());
    }

    // Which TLS versions does the server actually accept?
    static void tls() throws Exception {
        String certs = System.getProperty("certs");
        Path out = Files.createTempDirectory("e3");
        TransferServer s = new TransferServer(0, out); s.start();
        SSLContext sc = TlsContextFactory.serverContext(Path.of(certs, "server-keystore.p12"), "changeit".toCharArray());
        s.startTls(0, sc);
        System.out.println("server context default protocols: " + Arrays.toString(sc.getDefaultSSLParameters().getProtocols()));
        SSLContext cc = TlsContextFactory.clientContext(Path.of(certs, "client-truststore.p12"), "changeit".toCharArray());
        for (String proto : new String[]{"TLSv1.3", "TLSv1.2", "TLSv1.1"}) {
            try (SSLSocket sock = (SSLSocket) cc.getSocketFactory().createSocket("localhost", s.getTlsPort())) {
                sock.setEnabledProtocols(new String[]{proto});
                SSLParameters p = sock.getSSLParameters(); p.setEndpointIdentificationAlgorithm("HTTPS"); sock.setSSLParameters(p);
                sock.startHandshake();
                System.out.println("client forced to " + proto + " -> handshake OK, negotiated " + sock.getSession().getProtocol());
            } catch (Exception e) { System.out.println("client forced to " + proto + " -> REJECTED (" + e.getClass().getSimpleName() + ")"); }
        }
        s.stop();
    }

    // What does FIM report for a rename?
    static void fimRename() throws Exception {
        Path root = Files.createTempDirectory("e6"); Files.writeString(root.resolve("orig.txt"), "hello");
        Set<String> ex = Set.of("transfer.wal", "integrity-baseline.txt", "integrity-events.log");
        FileIntegrityMonitor f = FileIntegrityMonitor.withFreshBaseline(root, root.resolve("integrity-baseline.txt"), root.resolve("integrity-events.log"), ex);
        f.start();
        Files.move(root.resolve("orig.txt"), root.resolve("renamed.txt"));
        Thread.sleep(1200);
        for (IntegrityEvent e : f.getEventStore().loadAll()) System.out.println("event: " + e.type + " " + e.path.getFileName());
        f.stop();
    }

    // Is completion really "exactly once"? (The comment on finalizeIfComplete says so.)
    static void completeCount() throws Exception {
        Path out = Files.createTempDirectory("e7"), in = Files.createTempDirectory("e7in");
        TransferServer s = new TransferServer(0, out); s.start();
        TransferProcessor p = s.getProcessor();
        UdpTransferServer u = new UdpTransferServer(0, p); u.start();
        Path f = in.resolve("small.txt"); Files.writeString(f, "one chunk of data");
        UdpTransferClient.Outcome o = UdpTransferClient.sendFile("localhost", u.getPort(), f, 500, 3);
        Thread.sleep(500);
        System.out.println("UDP: TransfersCompleted after 1 transfer:              " + p.getTransfersCompleted());
        byte[] data = Files.readAllBytes(f);
        FileChunk dup = FileChunk.newBuilder().setTransferId(o.transferId).setSequenceNumber(0).setData(ByteString.copyFrom(data)).setChunkChecksum(ChecksumUtils.sha256Hex(data)).build();
        byte[] msg = TransferMessage.newBuilder().setChunk(dup).build().toByteArray();
        try (DatagramSocket ds = new DatagramSocket()) { for (int i = 0; i < 3; i++) ds.send(new DatagramPacket(msg, msg.length, InetAddress.getLoopbackAddress(), u.getPort())); }
        Thread.sleep(600);
        System.out.println("UDP: TransfersCompleted after 3 duplicate re-sends:    " + p.getTransfersCompleted());
        for (int i = 0; i < 3; i++) try (Socket sock = new Socket("localhost", s.getPort())) {
            DataOutputStream o2 = new DataOutputStream(sock.getOutputStream()); DataInputStream i2 = new DataInputStream(sock.getInputStream());
            FramingUtils.writeFrame(o2, TransferMessage.newBuilder().setResumeRequest(ResumeRequest.newBuilder().setTransferId(o.transferId)).build().toByteArray());
            FramingUtils.readFrame(i2);
        }
        Thread.sleep(600);
        System.out.println("TCP: TransfersCompleted after 3 resume-requests on it: " + p.getTransfersCompleted());
        u.stop(); s.stop();
    }

    // Show real bytes: framed Protobuf message and one WAL record.
    static String hex(byte[] b) { StringBuilder s = new StringBuilder(); for (byte x : b) s.append(String.format("%02x ", x)); return s.toString().trim(); }
    static void hexdump() throws Exception {
        FileChunk c = FileChunk.newBuilder().setTransferId("t1").setSequenceNumber(3).setData(ByteString.copyFromUtf8("hi")).setChunkChecksum("ab").build();
        byte[] proto = TransferMessage.newBuilder().setChunk(c).build().toByteArray();
        System.out.println("protobuf bytes (" + proto.length + "): " + hex(proto));
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        FramingUtils.writeFrame(new DataOutputStream(bos), proto);
        System.out.println("framed on the wire (" + bos.size() + "): " + hex(bos.toByteArray()));
        Path wal = Files.createTempFile("e9", ".wal"); Files.delete(wal);
        try (WalWriter w = new WalWriter(wal, WalWriter.FlushPolicy.EVERY_RECORD)) { w.append("hi".getBytes()); }
        System.out.println("one WAL record for payload 'hi' (" + Files.size(wal) + "): " + hex(Files.readAllBytes(wal)));
    }
}
