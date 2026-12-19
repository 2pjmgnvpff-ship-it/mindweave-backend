import Foundation
import os
import Security

/// Thread-safe, disk-backed `.m4a` + sidecar metadata store for native iOS voice recordings.
///
/// Security & privacy invariants (`MW-010`):
/// - All `.m4a` recordings and `.json` sidecars are stored inside
///   `Application Support/PendingVoiceCaptures/` with strict Class A
///   `FileProtectionType.complete` (`NSFileProtectionComplete`) and `isExcludedFromBackup = true`.
/// - Maximum retention TTL is strictly capped at 24 hours (`ttlSeconds = 86_400`), with
///   immediate deletion upon confirmed server upload (`acknowledgeUploaded` / `discard`) and
///   complete wipe on logout/account deletion via `purgeAllLocalAudio()`.
/// - Access via `mindweave://app/__native_audio/<id>.m4a` requires a per-launch
///   cryptographically random 256-bit `sessionToken` (`X-MW-Audio-Token` header or `?token=` query).
final class NativeAudioStore: @unchecked Sendable {
    static let shared = NativeAudioStore()

    private struct Entry: Sendable {
        let fileURL: URL
        let sidecarURL: URL
        let createdAt: Date
    }

    /// Per-launch cryptographically random 256-bit hex token authenticating `/__native_audio/` requests.
    let sessionToken: String

    private let lock = OSAllocatedUnfairLock<[String: Entry]>(initialState: [:])
    private let storeDirectory: URL
    private let ttlSeconds: TimeInterval = 24 * 60 * 60 // 24 hours max retention

    private init() {
        self.sessionToken = Self.generateSessionToken()
        let appSupport = FileManager.default.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first ?? FileManager.default.temporaryDirectory
        let dir = appSupport.appendingPathComponent("PendingVoiceCaptures", isDirectory: true)
        self.storeDirectory = dir
        Self.ensureProtectedDirectory(dir)
        bootstrapExistingEntries()
        pruneExpired()
    }

    /// Constant-time verification of the per-launch native audio session token.
    func isValidSessionToken(_ candidate: String?) -> Bool {
        guard let candidate, !candidate.isEmpty else { return false }
        let expectedBytes = Array(sessionToken.utf8)
        let candidateBytes = Array(candidate.utf8)
        guard expectedBytes.count == candidateBytes.count else { return false }
        var diff: UInt8 = 0
        for idx in 0..<expectedBytes.count {
            diff |= expectedBytes[idx] ^ candidateBytes[idx]
        }
        return diff == 0
    }

    /// Allocates a Class A protected file URL for writing a new `.m4a` recording.
    func makeRecordingURL(sessionId: String) -> URL {
        pruneExpired()
        let safeID = Self.sanitizeID(sessionId)
        Self.ensureProtectedDirectory(storeDirectory)
        return storeDirectory.appendingPathComponent("\(safeID).m4a")
    }

    /// Immediately enforces Class A `FileProtectionType.complete` + backup exclusion on an active
    /// recording file right after creation so interrupted/crashed captures never remain unprotected.
    func protectRecordingFile(at fileURL: URL) {
        Self.applyFileProtection(fileURL)
    }

    /// Registers a finalized `.m4a` recording (and optional sidecar metadata JSON) and returns
    /// its authenticated same-origin `mindweave://app/__native_audio/<id>.m4a?token=...` URL.
    func register(
        sessionId: String,
        fileURL: URL,
        metadata: [String: Any]? = nil
    ) -> String {
        pruneExpired()
        let safeID = Self.sanitizeID(sessionId)
        let sidecarURL = storeDirectory.appendingPathComponent("\(safeID).json")

        Self.applyFileProtection(fileURL)
        if let metadata,
           let jsonData = try? JSONSerialization.data(withJSONObject: metadata, options: []) {
            try? jsonData.write(to: sidecarURL, options: [.atomic, .completeFileProtection])
            Self.applyFileProtection(sidecarURL)
        }

        let entry = Entry(fileURL: fileURL, sidecarURL: sidecarURL, createdAt: Date())
        lock.withLock { entries in
            entries[safeID] = entry
        }
        return "mindweave://app/__native_audio/\(safeID).m4a?token=\(sessionToken)"
    }

    /// Reads the full `.m4a` bytes for `MindWeaveSchemeHandler` WITHOUT deleting the backstop file.
    /// Deletion happens strictly via `acknowledgeUploaded(sessionId:)`, `discard(sessionId:)`, or `purgeAllLocalAudio()`.
    func read(sessionId: String) -> Data? {
        guard let fileURL = resolvedFileURL(for: sessionId) else {
            return nil
        }
        return try? Data(contentsOf: fileURL, options: [.mappedIfSafe])
    }

    /// Returns total byte size of a stored `.m4a` file without loading it into memory.
    func fileSize(sessionId: String) -> Int? {
        guard let fileURL = resolvedFileURL(for: sessionId),
              let attrs = try? FileManager.default.attributesOfItem(atPath: fileURL.path),
              let size = attrs[.size] as? NSNumber else {
            return nil
        }
        return size.intValue
    }

    /// Reads an exact byte slice `[offset ..< offset + length]` via `FileHandle` so CoreMedia
    /// `Range: bytes=0-1` probes never pull the entire `.m4a` into RAM.
    func readSlice(sessionId: String, offset: Int, length: Int) -> Data? {
        guard offset >= 0, length >= 0, let fileURL = resolvedFileURL(for: sessionId) else {
            return nil
        }
        if length == 0 {
            return Data()
        }
        guard let handle = try? FileHandle(forReadingFrom: fileURL) else {
            return nil
        }
        defer { try? handle.close() }
        do {
            try handle.seek(toOffset: UInt64(offset))
            return try handle.read(upToCount: length) ?? Data()
        } catch {
            return nil
        }
    }

    /// Permanently removes the backstop `.m4a` and sidecar JSON after JS confirms HTTP 2xx receipt.
    func acknowledgeUploaded(sessionId: String) {
        discard(sessionId: sessionId)
    }

    /// Immediately deletes an aborted/cancelled or confirmed recording and its sidecar JSON.
    func discard(sessionId: String) {
        let safeID = Self.sanitizeID(sessionId)
        guard !safeID.isEmpty else { return }
        let removed = lock.withLock { entries in
            entries.removeValue(forKey: safeID)
        }
        let m4aURL = removed?.fileURL ?? storeDirectory.appendingPathComponent("\(safeID).m4a")
        let sidecarURL = removed?.sidecarURL ?? storeDirectory.appendingPathComponent("\(safeID).json")
        try? FileManager.default.removeItem(at: m4aURL)
        try? FileManager.default.removeItem(at: sidecarURL)
    }

    /// Permanently wipes EVERY local voice capture `.m4a`, `.json` sidecar (including orphaned
    /// crash files), and temporary share/preview directories. Invoked on logout and account deletion.
    @discardableResult
    func purgeAllLocalAudio() -> Int {
        let trackedURLs: [URL] = lock.withLock { entries in
            var urls: [URL] = []
            for entry in entries.values {
                urls.append(entry.fileURL)
                urls.append(entry.sidecarURL)
            }
            entries.removeAll()
            return urls
        }

        var deletedCount = 0
        var seenPaths: Set<String> = []
        for url in trackedURLs {
            seenPaths.insert(url.path)
            if FileManager.default.fileExists(atPath: url.path) {
                if (try? FileManager.default.removeItem(at: url)) != nil {
                    deletedCount += 1
                }
            }
        }

        if let dirContents = try? FileManager.default.contentsOfDirectory(
            at: storeDirectory,
            includingPropertiesForKeys: nil,
            options: []
        ) {
            for url in dirContents where !seenPaths.contains(url.path) {
                if (try? FileManager.default.removeItem(at: url)) != nil {
                    deletedCount += 1
                }
            }
        }

        Self.cleanupStaleTempDirectories()
        return deletedCount
    }

    /// Convenience alias for `purgeAllLocalAudio()`.
    @discardableResult
    func purgeAll() -> Int {
        purgeAllLocalAudio()
    }

    /// Purges expired recordings older than `ttlSeconds` (24h).
    func pruneExpired() {
        let cutoff = Date().addingTimeInterval(-ttlSeconds)
        let staleURLs: [URL] = lock.withLock { entries in
            var collected: [URL] = []
            for (key, entry) in entries where entry.createdAt < cutoff {
                entries.removeValue(forKey: key)
                collected.append(entry.fileURL)
                collected.append(entry.sidecarURL)
            }
            return collected
        }
        for url in staleURLs {
            try? FileManager.default.removeItem(at: url)
        }
    }

    /// Sweeps any orphaned `mw-share-*`, `mw-ql-*`, and `mw-upload-*` temp entries left behind by abrupt kills.
    static func cleanupStaleTempDirectories() {
        let tmpDir = FileManager.default.temporaryDirectory
        guard let items = try? FileManager.default.contentsOfDirectory(
            at: tmpDir,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else {
            return
        }
        for item in items {
            let name = item.lastPathComponent
            if name.hasPrefix("mw-share-") || name.hasPrefix("mw-ql-") || name.hasPrefix("mw-upload-") {
                try? FileManager.default.removeItem(at: item)
            }
        }
    }

    // MARK: - Helpers

    private func resolvedFileURL(for sessionId: String) -> URL? {
        let safeID = Self.sanitizeID(sessionId)
        guard !safeID.isEmpty else { return nil }
        let fileURL: URL = lock.withLock { entries in
            entries[safeID]?.fileURL ?? storeDirectory.appendingPathComponent("\(safeID).m4a")
        }
        guard FileManager.default.fileExists(atPath: fileURL.path) else {
            return nil
        }
        return fileURL
    }

    private func bootstrapExistingEntries() {
        guard let urls = try? FileManager.default.contentsOfDirectory(
            at: storeDirectory,
            includingPropertiesForKeys: [.creationDateKey],
            options: [.skipsHiddenFiles]
        ) else {
            return
        }
        var loaded: [String: Entry] = [:]
        for url in urls {
            Self.applyFileProtection(url)
            guard url.pathExtension.lowercased() == "m4a" else { continue }
            let safeID = Self.sanitizeID(url.deletingPathExtension().lastPathComponent)
            guard !safeID.isEmpty else { continue }
            let created = (try? url.resourceValues(forKeys: [.creationDateKey]).creationDate) ?? Date()
            let sidecar = storeDirectory.appendingPathComponent("\(safeID).json")
            loaded[safeID] = Entry(fileURL: url, sidecarURL: sidecar, createdAt: created)
        }
        let loadedSnapshot = loaded
        lock.withLock { entries in
            entries.merge(loadedSnapshot) { current, _ in current }
        }
    }

    static func sanitizeID(_ raw: String) -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        let cleaned = raw.unicodeScalars.filter { allowed.contains($0) }
        return String(String.UnicodeScalarView(cleaned).prefix(64))
    }

    private static func generateSessionToken() -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        let status = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        if status == errSecSuccess {
            return bytes.map { String(format: "%02x", $0) }.joined()
        }
        return (UUID().uuidString + UUID().uuidString).replacingOccurrences(of: "-", with: "").lowercased()
    }

    private static func ensureProtectedDirectory(_ dir: URL) {
        if !FileManager.default.fileExists(atPath: dir.path) {
            try? FileManager.default.createDirectory(
                at: dir,
                withIntermediateDirectories: true,
                attributes: [.protectionKey: FileProtectionType.complete]
            )
        } else {
            try? FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.complete],
                ofItemAtPath: dir.path
            )
        }
        var mutableDir = dir
        var resourceValues = URLResourceValues()
        resourceValues.isExcludedFromBackup = true
        try? mutableDir.setResourceValues(resourceValues)
    }

    private static func applyFileProtection(_ url: URL) {
        try? FileManager.default.setAttributes(
            [.protectionKey: FileProtectionType.complete],
            ofItemAtPath: url.path
        )
        var mutableURL = url
        var resourceValues = URLResourceValues()
        resourceValues.isExcludedFromBackup = true
        try? mutableURL.setResourceValues(resourceValues)
    }
}
