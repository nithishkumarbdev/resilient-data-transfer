package com.nithish.filetransfer;

import com.google.protobuf.ByteString;
import com.nithish.filetransfer.proto.FileChunk;
import com.nithish.filetransfer.proto.FileMetadata;
import com.nithish.filetransfer.proto.TransferMessage;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.net.Socket;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.UUID;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Phase 6 security review: a real exploit attempt against the real
 * server, not a unit test of a validation method in isolation. This
 * documents a genuine bug found during this review -- filename from the
 * network was passed straight into outputDir.resolve() with no
 * validation, across all three transports.
 */
class SecurityRegressionTest {

    private TransferServer server;
    private Path outputDir;

    @AfterEach
    void tearDown() throws Exception {
        if (server != null) server.stop();
    }

    @Test
    @DisplayName("A path-traversal filename is rejected and never escapes the output directory")
    void pathTraversalFilenameIsRejected() throws Exception {
        outputDir = Files.createTempDirectory("security-traversal-out");
        Path escapeTarget = Files.createTempDirectory("security-traversal-victim").resolve("pwned.txt");

        server = new TransferServer(0, outputDir);
        server.start();

        // Compute a relative path from outputDir to a file OUTSIDE it, the
        // way a real attacker would craft the filename.
        String traversal = outputDir.relativize(escapeTarget.getParent()).toString() + "/" + escapeTarget.getFileName();

        String transferId = UUID.randomUUID().toString();
        byte[] content = "attacker-controlled content".getBytes();

        try (Socket socket = new Socket("localhost", server.getPort());
             DataOutputStream out = new DataOutputStream(socket.getOutputStream());
             DataInputStream in = new DataInputStream(socket.getInputStream())) {

            FileMetadata metadata = FileMetadata.newBuilder()
                    .setTransferId(transferId)
                    .setFilename(traversal) // e.g. "../security-traversal-victimXXXX/pwned.txt"
                    .setTotalSize(content.length)
                    .setTotalChunks(1)
                    .setFileChecksum(ChecksumUtils.sha256Hex(content))
                    .setChunkSize(FileChunker.DEFAULT_CHUNK_SIZE)
                    .build();
            FramingUtils.writeFrame(out, TransferMessage.newBuilder().setMetadata(metadata).build().toByteArray());

            FileChunk chunk = FileChunk.newBuilder()
                    .setTransferId(transferId).setSequenceNumber(0)
                    .setData(ByteString.copyFrom(content))
                    .setChunkChecksum(ChecksumUtils.sha256Hex(content))
                    .build();
            FramingUtils.writeFrame(out, TransferMessage.newBuilder().setChunk(chunk).build().toByteArray());
        }

        Thread.sleep(300);

        assertFalse(Files.exists(escapeTarget), "The attacker-controlled file must NOT have been written outside outputDir");
        assertNull(server.getTransferState(transferId), "A rejected transfer must never be registered");
    }

    @Test
    @DisplayName("A plain '..' filename (no subdirectory) is rejected")
    void bareDotDotFilenameIsRejected() throws Exception {
        outputDir = Files.createTempDirectory("security-dotdot-out");
        server = new TransferServer(0, outputDir);
        server.start();

        assertThrows(java.io.IOException.class, () ->
                server.getProcessor().registerOrGetTransfer(
                        FileMetadata.newBuilder()
                                .setTransferId("dotdot-test").setFilename("..")
                                .setTotalSize(0).setTotalChunks(0).setFileChecksum("")
                                .setChunkSize(FileChunker.DEFAULT_CHUNK_SIZE).build(),
                        "TCP"));
    }

    @Test
    @DisplayName("A filename containing a forward slash is rejected even without '..'")
    void slashInFilenameIsRejected() throws Exception {
        outputDir = Files.createTempDirectory("security-slash-out");
        server = new TransferServer(0, outputDir);
        server.start();

        assertThrows(java.io.IOException.class, () ->
                server.getProcessor().registerOrGetTransfer(
                        FileMetadata.newBuilder()
                                .setTransferId("slash-test").setFilename("subdir/evil.txt")
                                .setTotalSize(0).setTotalChunks(0).setFileChecksum("")
                                .setChunkSize(FileChunker.DEFAULT_CHUNK_SIZE).build(),
                        "TCP"));
    }

    @Test
    @DisplayName("A zero chunk_size with a nonzero chunk count is rejected (would collapse all offsets to 0)")
    void zeroChunkSizeIsRejected() throws Exception {
        outputDir = Files.createTempDirectory("security-chunksize-out");
        server = new TransferServer(0, outputDir);
        server.start();

        assertThrows(java.io.IOException.class, () ->
                server.getProcessor().registerOrGetTransfer(
                        FileMetadata.newBuilder()
                                .setTransferId("chunksize-test").setFilename("ok.txt")
                                .setTotalSize(100).setTotalChunks(5).setFileChecksum("")
                                .setChunkSize(0).build(),
                        "TCP"));
    }

    @Test
    @DisplayName("A legitimate plain filename still works normally after the validation was added")
    void legitimateFilenameStillWorks() throws Exception {
        outputDir = Files.createTempDirectory("security-legit-out");
        server = new TransferServer(0, outputDir);
        server.start();

        Path input = Files.createTempFile("security-legit-in", ".txt");
        Files.writeString(input, "perfectly normal file");

        String transferId = TransferClient.sendFile("localhost", server.getPort(), input);
        Thread.sleep(300);

        assertTrue(Files.exists(outputDir.resolve(input.getFileName().toString())));
        assertNotNull(server.getTransferState(transferId));
    }
}
