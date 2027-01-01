import Foundation
import os
import WebKit

/// Strictly `Sendable` immutable cached bundle asset payload for off-main-thread serving.
fileprivate struct CachedBundleAsset: Sendable {
    let data: Data
    let mimeType: String
    let cacheControl: String
}

/// Strictly `Sendable` local HTTP response payload computed off `@MainActor` and handed back
/// to `@MainActor` where non-`Sendable` `any WKURLSchemeTask` is invoked safely.
struct LocalSchemePayload: Sendable {
    let statusCode: Int
    let headers: [String: String]
    let body: Data
}

/// Strictly `Sendable` HTTP/URL response snapshot extracted off `@MainActor` inside `URLSessionDataDelegate`
/// so non-`Sendable` `URLResponse` never crosses into `MainActor.assumeIsolated` under Swift 6.0 `complete`.
fileprivate struct UpstreamResponseSnapshot: Sendable {
    let isHTTP: Bool
    let statusCode: Int
    let headers: [String: String]
    let mimeType: String?
    let expectedContentLength: Int
    let textEncodingName: String?
}

/// Composite key scoping `URLSessionTask.taskIdentifier` by its owning `URLSession` instance so
/// standard JSON tasks (`session`) and SSE tasks (`sseSession`) NEVER collide on `taskIdentifier == 1`.
fileprivate struct SessionTaskKey: Hashable, Sendable {
    let sessionID: ObjectIdentifier
    let taskIdentifier: Int
}

/// Custom `WKURLSchemeHandler` serving offline bundled `WebBundle/` assets on `mindweave://app/`,
/// native voice `.m4a` clips on `mindweave://app/__native_audio/<id>.m4a` (with RFC 9110 `206`
/// Range support), and transparently proxying `/v1/*`, `/readyz`, and `/healthz` (including SSE streams
/// and HTTP `206 Partial Content` media streaming) to the configured MindWeave backend server.
@MainActor
final class MindWeaveSchemeHandler: NSObject, WKURLSchemeHandler {
    nonisolated static let scheme = "mindweave"
    nonisolated static let appHost = "app"
    nonisolated static let appOrigin = "\(scheme)://\(appHost)"
    nonisolated static let entryURL = URL(string: "mindweave://app/")!
    /// Strict Content-Security-Policy matching FastAPI `_DEFAULT_CSP` (`src/mindweave/main.py`).
    nonisolated static let htmlContentSecurityPolicy =
        "default-src 'self'; script-src 'self'; script-src-attr 'none'; "
        + "style-src 'self' 'unsafe-inline'; "
        + "img-src 'self' blob: data:; media-src 'self' blob: data:; font-src 'self' data:; "
        + "connect-src 'self'; worker-src 'self'; manifest-src 'self'; object-src 'none'; "
        + "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"

    /// Non-isolated owner of isolated ephemeral `URLSession`s (standard API + long-lived SSE) so
    /// `deinit` cleanly invalidates sockets without touching `@MainActor` properties or retain cycles.
    private final class SessionHolder: @unchecked Sendable {
        var session: URLSession?
        var sseSession: URLSession?
        var mediaURLCache: URLCache?

        deinit {
            mediaURLCache?.removeAllCachedResponses()
            session?.invalidateAndCancel()
            sseSession?.invalidateAndCancel()
        }
    }

    /// Bounded RAM-only (`0` bytes disk) slice store eliminating `25x HTTP 206` CoreMedia Range polling storms
    /// on `/v1/materials/<id>/media` while preserving Class-A zero-disk security (`Part II #11`).
    fileprivate struct CachedMediaSliceEntry: Sendable {
        let data: Data
        let mimeType: String
        let expiresAtUptime: TimeInterval
    }

    fileprivate struct EphemeralMediaSliceStore: Sendable {
        var entries: [String: CachedMediaSliceEntry] = [:]
        var order: [String] = []
        var totalBytes: Int = 0

        mutating func removeAll() {
            entries.removeAll()
            order.removeAll()
            totalBytes = 0
        }

        mutating func remove(key: String) {
            if let removed = entries.removeValue(forKey: key) {
                totalBytes = max(0, totalBytes - removed.data.count)
            }
            order.removeAll(where: { $0 == key })
        }

        mutating func lookup(key: String, nowUptime: TimeInterval) -> CachedMediaSliceEntry? {
            guard let entry = entries[key] else { return nil }
            if nowUptime > entry.expiresAtUptime {
                remove(key: key)
                return nil
            }
            return entry
        }

        mutating func insert(
            key: String,
            entry: CachedMediaSliceEntry,
            maxTotalBytes: Int,
            nowUptime: TimeInterval
        ) {
            guard !entry.data.isEmpty, entry.data.count <= maxTotalBytes else { return }
            let expiredKeys = entries.compactMap { k, v in nowUptime > v.expiresAtUptime ? k : nil }
            for expired in expiredKeys {
                remove(key: expired)
            }
            remove(key: key)
            while totalBytes + entry.data.count > maxTotalBytes, let oldest = order.first {
                remove(key: oldest)
            }
            entries[key] = entry
            order.append(key)
            totalBytes += entry.data.count
        }
    }

    fileprivate struct InFlightMediaAssembly: Sendable {
        let cacheKey: String
        var mimeType: String
        var expectedFullTotalBytes: Int?
        var isEligible: Bool
        var buffer: Data
    }

    /// Weak delegate proxy that breaks the `URLSession -> delegate` retain cycle, blocks cross-origin
    /// 3xx redirects that could leak `Authorization` headers (`MW-041`), restricts `URLCache` strictly
    /// to in-memory `/v1/materials/.../media` responses (`Part II #11`), and forwards callbacks on `.main`.
    private final class SessionDelegateProxy: NSObject, URLSessionDataDelegate, @unchecked Sendable {
        weak var owner: MindWeaveSchemeHandler?

        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            willPerformHTTPRedirection response: HTTPURLResponse,
            newRequest request: URLRequest,
            completionHandler: @escaping (URLRequest?) -> Void
        ) {
            guard let originalURL = task.originalRequest?.url,
                  let nextURL = request.url,
                  MindWeaveSchemeHandler.isSameOrigin(originalURL, nextURL) else {
                // Fail-closed: never forward Authorization/cookies across origins via 3xx redirect.
                completionHandler(nil)
                return
            }
            completionHandler(request)
        }

        func urlSession(
            _ session: URLSession,
            dataTask: URLSessionDataTask,
            willCacheResponse proposedResponse: CachedURLResponse,
            completionHandler: @escaping (CachedURLResponse?) -> Void
        ) {
            guard let originalReq = dataTask.originalRequest,
                  let targetURL = originalReq.url,
                  MindWeaveSchemeHandler.isCacheableMaterialMediaRequest(originalReq, targetURL: targetURL) else {
                completionHandler(nil)
                return
            }
            completionHandler(
                CachedURLResponse(
                    response: proposedResponse.response,
                    data: proposedResponse.data,
                    userInfo: proposedResponse.userInfo,
                    storagePolicy: .allowedInMemoryOnly
                )
            )
        }

        func urlSession(
            _ session: URLSession,
            dataTask: URLSessionDataTask,
            didReceive response: URLResponse,
            completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
        ) {
            let taskKey = SessionTaskKey(
                sessionID: ObjectIdentifier(session),
                taskIdentifier: dataTask.taskIdentifier
            )
            let snapshot: UpstreamResponseSnapshot
            if let httpResponse = response as? HTTPURLResponse {
                snapshot = UpstreamResponseSnapshot(
                    isHTTP: true,
                    statusCode: httpResponse.statusCode,
                    headers: MindWeaveSchemeHandler.filteredResponseHeaders(from: httpResponse),
                    mimeType: httpResponse.mimeType,
                    expectedContentLength: -1,
                    textEncodingName: httpResponse.textEncodingName
                )
            } else {
                snapshot = UpstreamResponseSnapshot(
                    isHTTP: false,
                    statusCode: 200,
                    headers: [:],
                    mimeType: response.mimeType,
                    expectedContentLength: Int(clamping: response.expectedContentLength),
                    textEncodingName: response.textEncodingName
                )
            }
            let disposition = MainActor.assumeIsolated { () -> URLSession.ResponseDisposition in
                guard let owner else { return .cancel }
                return owner.handleDidReceive(responseSnapshot: snapshot, forTaskKey: taskKey)
            }
            completionHandler(disposition)
        }

        func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
            let taskKey = SessionTaskKey(
                sessionID: ObjectIdentifier(session),
                taskIdentifier: dataTask.taskIdentifier
            )
            MainActor.assumeIsolated {
                owner?.handleDidReceive(data: data, forTaskKey: taskKey)
            }
        }

        func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
            let taskKey = SessionTaskKey(
                sessionID: ObjectIdentifier(session),
                taskIdentifier: task.taskIdentifier
            )
            MainActor.assumeIsolated {
                owner?.handleDidComplete(taskKey: taskKey, error: error)
            }
        }
    }

    private let config: ServerConfigStore
    private let bundleRootURL: URL?
    private let localIOQueue = DispatchQueue(
        label: "app.mindweave.scheme.io",
        qos: .userInitiated,
        attributes: .concurrent
    )
    private let assetCache = OSAllocatedUnfairLock<[String: CachedBundleAsset]>(initialState: [:])
    nonisolated static let maxCachedAssetBytes = 2 * 1024 * 1024
    nonisolated static let ephemeralMediaCacheMemoryBytes = 16 * 1024 * 1024
    nonisolated static let maxSingleMediaSliceCacheBytes = 4 * 1024 * 1024
    nonisolated static let ephemeralMediaSliceTTLSeconds: TimeInterval = 60.0
    private let ephemeralMediaURLCache: URLCache
    private let mediaSliceCache = OSAllocatedUnfairLock<EphemeralMediaSliceStore>(
        initialState: EphemeralMediaSliceStore()
    )

    // Strictly @MainActor-pinned non-Sendable WKURLSchemeTask maps (zero cross-actor capture!).
    private var pendingLocalTasks: [ObjectIdentifier: any WKURLSchemeTask] = [:]
    private var pendingProxyPreTasks: [ObjectIdentifier: any WKURLSchemeTask] = [:]
    private var activeLocalDeliveryIDs: Set<ObjectIdentifier> = []
    private var stoppedLocalTaskIDs: Set<ObjectIdentifier> = []

    private let lock = NSLock()
    private var activeTasks: [ObjectIdentifier: URLSessionDataTask] = [:]
    private var activeTaskKeys: [ObjectIdentifier: SessionTaskKey] = [:]
    private var schemeTasksByDataTask: [SessionTaskKey: any WKURLSchemeTask] = [:]
    private var schemeTaskIDsByDataTask: [SessionTaskKey: ObjectIdentifier] = [:]
    private var originalURLsByDataTask: [SessionTaskKey: URL] = [:]
    private var upstreamRequestsByDataTask: [SessionTaskKey: URLRequest] = [:]
    private var uploadTempFilesByDataTask: [SessionTaskKey: URL] = [:]
    private var inFlightMediaAssemblers: [SessionTaskKey: InFlightMediaAssembly] = [:]
    private var stoppedTasks: Set<ObjectIdentifier> = []
    private var receivedResponseTasks: Set<ObjectIdentifier> = []
    private var retriedSchemeTasks: Set<ObjectIdentifier> = []

    private let delegateProxy: SessionDelegateProxy
    private let sessionHolder = SessionHolder()

    init(config: ServerConfigStore) {
        self.config = config
        self.bundleRootURL = Bundle.main.url(forResource: "WebBundle", withExtension: nil)?
            .resolvingSymlinksInPath()
            .standardizedFileURL
        self.delegateProxy = SessionDelegateProxy()
        // Class-A zero-disk security (`Part II #11`): 16 MB in-memory ephemeral URLCache with 0 bytes disk capacity!
        let mediaCache = URLCache(
            memoryCapacity: Self.ephemeralMediaCacheMemoryBytes,
            diskCapacity: 0,
            directory: nil
        )
        self.ephemeralMediaURLCache = mediaCache
        super.init()
        self.delegateProxy.owner = self

        // Standard JSON/media session: ephemeral isolated cookie storage (zero cross-account shared jar leak!),
        // RAM-only `mediaCache` (`diskCapacity: 0`) gated strictly to `/v1/materials/.../media`,
        // crisp 60s request timeout and 180s resource cap (`MW-041` / `Part II #11`).
        let sessionConfig = URLSessionConfiguration.ephemeral
        sessionConfig.requestCachePolicy = .reloadIgnoringLocalCacheData
        sessionConfig.urlCache = mediaCache
        sessionConfig.waitsForConnectivity = false
        sessionConfig.timeoutIntervalForRequest = 60
        sessionConfig.timeoutIntervalForResource = 180
        sessionConfig.httpShouldSetCookies = true
        sessionConfig.httpCookieAcceptPolicy = .onlyFromMainDocumentDomain

        // Dedicated long-lived SSE session: generous idle & resource timeouts so active Cupid SSE
        // streams never suffer spurious 60s/300s cutoffs (`MW-041`).
        let sseConfig = URLSessionConfiguration.ephemeral
        sseConfig.requestCachePolicy = .reloadIgnoringLocalCacheData
        sseConfig.urlCache = nil
        sseConfig.waitsForConnectivity = false
        sseConfig.timeoutIntervalForRequest = 300
        sseConfig.timeoutIntervalForResource = 3600
        sseConfig.httpShouldSetCookies = true
        sseConfig.httpCookieAcceptPolicy = .onlyFromMainDocumentDomain

        self.sessionHolder.mediaURLCache = mediaCache
        self.sessionHolder.session = URLSession(
            configuration: sessionConfig,
            delegate: delegateProxy,
            delegateQueue: .main
        )
        self.sessionHolder.sseSession = URLSession(
            configuration: sseConfig,
            delegate: delegateProxy,
            delegateQueue: .main
        )
    }

    /// Purges all decrypted media responses from the 16 MB RAM-only `URLCache` and Range slice buffer (`Part II #11`).
    func clearEphemeralMediaCache() {
        ephemeralMediaURLCache.removeAllCachedResponses()
        mediaSliceCache.withLock { store in
            store.removeAll()
        }
        lock.lock()
        inFlightMediaAssemblers.removeAll()
        lock.unlock()
    }

    /// Cancels all in-flight upstream and local tasks, purges tracking maps, and deletes upload temp files.
    func cancelAllTasks() {
        pendingLocalTasks.removeAll()
        pendingProxyPreTasks.removeAll()
        activeLocalDeliveryIDs.removeAll()
        stoppedLocalTaskIDs.removeAll()

        let tasksToCancel: [URLSessionDataTask]
        let tempFilesToDelete: [URL]
        lock.lock()
        tasksToCancel = Array(activeTasks.values)
        tempFilesToDelete = Array(uploadTempFilesByDataTask.values)
        activeTasks.removeAll()
        activeTaskKeys.removeAll()
        schemeTasksByDataTask.removeAll()
        schemeTaskIDsByDataTask.removeAll()
        originalURLsByDataTask.removeAll()
        upstreamRequestsByDataTask.removeAll()
        uploadTempFilesByDataTask.removeAll()
        inFlightMediaAssemblers.removeAll()
        stoppedTasks.removeAll()
        receivedResponseTasks.removeAll()
        retriedSchemeTasks.removeAll()
        lock.unlock()

        for task in tasksToCancel {
            task.cancel()
        }
        for url in tempFilesToDelete {
            try? FileManager.default.removeItem(at: url)
        }
    }

    /// Clears HTTP cookies and RAM-only media caches held by proxy sessions on logout/account reset (`MW-010`/`MW-041`/`Part II #11`).
    func clearSessionCookies() {
        clearEphemeralMediaCache()
        for session in [sessionHolder.session, sessionHolder.sseSession] {
            if let storage = session?.configuration.httpCookieStorage,
               let cookies = storage.cookies {
                for cookie in cookies {
                    storage.deleteCookie(cookie)
                }
            }
        }
        if let sharedCookies = HTTPCookieStorage.shared.cookies {
            for cookie in sharedCookies {
                HTTPCookieStorage.shared.deleteCookie(cookie)
            }
        }
    }

    // MARK: - WKURLSchemeHandler

    func webView(_ webView: WKWebView, start urlSchemeTask: any WKURLSchemeTask) {
        guard let requestURL = urlSchemeTask.request.url else {
            urlSchemeTask.didFailWithError(URLError(.badURL))
            return
        }

        if requestURL.path.hasPrefix("/__native_audio/") {
            serveNativeAudio(for: urlSchemeTask, requestURL: requestURL)
            return
        }

        if Self.shouldProxy(path: requestURL.path) {
            startUpstreamProxy(for: urlSchemeTask, requestURL: requestURL)
        } else {
            serveBundledAsset(for: urlSchemeTask, requestURL: requestURL)
        }
    }

    func webView(_ webView: WKWebView, stop urlSchemeTask: any WKURLSchemeTask) {
        let schemeID = ObjectIdentifier(urlSchemeTask as AnyObject)
        let wasPendingLocal = pendingLocalTasks.removeValue(forKey: schemeID) != nil
        pendingProxyPreTasks.removeValue(forKey: schemeID)
        if wasPendingLocal || activeLocalDeliveryIDs.contains(schemeID) {
            stoppedLocalTaskIDs.insert(schemeID)
        }

        let dataTaskToCancel: URLSessionDataTask?
        let tempFileToRemove: URL?
        lock.lock()
        dataTaskToCancel = activeTasks.removeValue(forKey: schemeID)
        let tid = activeTaskKeys.removeValue(forKey: schemeID)
        if dataTaskToCancel != nil, let tid {
            stoppedTasks.insert(schemeID)
            schemeTasksByDataTask.removeValue(forKey: tid)
            // Keep `schemeTaskIDsByDataTask[tid]` until `handleDidComplete` so `stoppedTasks` is always cleaned!
            originalURLsByDataTask.removeValue(forKey: tid)
            upstreamRequestsByDataTask.removeValue(forKey: tid)
            inFlightMediaAssemblers.removeValue(forKey: tid)
            tempFileToRemove = uploadTempFilesByDataTask.removeValue(forKey: tid)
            receivedResponseTasks.remove(schemeID)
            retriedSchemeTasks.remove(schemeID)
        } else {
            tempFileToRemove = nil
        }
        lock.unlock()

        // Immediately abort upstream socket / SSE stream so no background streams leak (`MW-041`).
        dataTaskToCancel?.cancel()
        if let tempFileToRemove {
            try? FileManager.default.removeItem(at: tempFileToRemove)
        }
    }

    // MARK: - Local Native Audio Serving (/__native_audio/<id>.m4a, Authenticated + RFC 9110 Range 206)

    private static func isAllowedNativeAudioOrigin(_ request: URLRequest, requestURL: URL) -> Bool {
        guard requestURL.scheme?.lowercased() == Self.scheme,
              requestURL.host?.lowercased() == Self.appHost else {
            return false
        }
        if let origin = request.value(forHTTPHeaderField: "Origin")?
            .trimmingCharacters(in: .whitespacesAndNewlines),
           !origin.isEmpty {
            let normalized = origin.lowercased()
            guard normalized == "\(Self.scheme)://\(Self.appHost)" else {
                return false
            }
        }
        if let referer = request.value(forHTTPHeaderField: "Referer")?
            .trimmingCharacters(in: .whitespacesAndNewlines),
           !referer.isEmpty {
            guard let refURL = URL(string: referer),
                  refURL.scheme?.lowercased() == Self.scheme,
                  refURL.host?.lowercased() == Self.appHost else {
                return false
            }
        }
        return true
    }

    private func serveNativeAudio(for urlSchemeTask: any WKURLSchemeTask, requestURL: URL) {
        let req = urlSchemeTask.request
        let headerToken = req.value(forHTTPHeaderField: "X-MW-Audio-Token")
        let queryToken = URLComponents(url: requestURL, resolvingAgainstBaseURL: false)?
            .queryItems?
            .first(where: { $0.name == "token" })?
            .value
        let suppliedToken = (headerToken?.isEmpty == false) ? headerToken : queryToken

        guard Self.isAllowedNativeAudioOrigin(req, requestURL: requestURL),
              NativeAudioStore.shared.isValidSessionToken(suppliedToken) else {
            deliverLocalPayload(
                LocalSchemePayload(
                    statusCode: 403,
                    headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store"],
                    body: Data("Forbidden".utf8)
                ),
                to: urlSchemeTask,
                url: requestURL
            )
            return
        }

        let filename = String(requestURL.path.dropFirst("/__native_audio/".count))
        guard filename.hasSuffix(".m4a") else {
            deliverLocalPayload(
                LocalSchemePayload(
                    statusCode: 400,
                    headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store"],
                    body: Data("Invalid audio path".utf8)
                ),
                to: urlSchemeTask,
                url: requestURL
            )
            return
        }
        let rawID = String(filename.dropLast(4))
        let safeID = NativeAudioStore.sanitizeID(rawID)
        guard !safeID.isEmpty, safeID == rawID else {
            deliverLocalPayload(
                LocalSchemePayload(
                    statusCode: 400,
                    headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store"],
                    body: Data("Invalid session ID".utf8)
                ),
                to: urlSchemeTask,
                url: requestURL
            )
            return
        }

        let schemeID = ObjectIdentifier(urlSchemeTask as AnyObject)
        let rangeHeader = req.value(forHTTPHeaderField: "Range")
        pendingLocalTasks[schemeID] = urlSchemeTask

        localIOQueue.async { [weak self] in
            let payload = Self.makeNativeAudioRangePayload(sessionId: safeID, rangeHeader: rangeHeader)
            Task { @MainActor [weak self] in
                guard let self,
                      let liveTask = self.pendingLocalTasks.removeValue(forKey: schemeID) else {
                    return
                }
                self.deliverLocalPayload(payload, to: liveTask, url: requestURL)
            }
        }
    }

    nonisolated private static func makeNativeAudioRangePayload(
        sessionId: String,
        rangeHeader: String?
    ) -> LocalSchemePayload {
        guard let total = NativeAudioStore.shared.fileSize(sessionId: sessionId) else {
            return LocalSchemePayload(
                statusCode: 404,
                headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store"],
                body: Data("Not Found".utf8)
            )
        }
        var baseHeaders: [String: String] = [
            "Content-Type": "audio/mp4",
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "Access-Control-Allow-Origin": "\(Self.scheme)://\(Self.appHost)",
        ]
        guard let parsedRange = parseByteRange(rangeHeader: rangeHeader, total: total) else {
            let fullData = NativeAudioStore.shared.read(sessionId: sessionId) ?? Data()
            baseHeaders["Content-Length"] = "\(fullData.count)"
            return LocalSchemePayload(statusCode: 200, headers: baseHeaders, body: fullData)
        }
        switch parsedRange {
        case .unsatisfiable:
            baseHeaders["Content-Range"] = "bytes */\(total)"
            baseHeaders["Content-Length"] = "0"
            return LocalSchemePayload(statusCode: 416, headers: baseHeaders, body: Data())
        case let .slice(start, end):
            let length = end - start + 1
            guard let chunk = NativeAudioStore.shared.readSlice(sessionId: sessionId, offset: start, length: length) else {
                return LocalSchemePayload(
                    statusCode: 404,
                    headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store"],
                    body: Data("Not Found".utf8)
                )
            }
            baseHeaders["Content-Range"] = "bytes \(start)-\(end)/\(total)"
            baseHeaders["Content-Length"] = "\(chunk.count)"
            return LocalSchemePayload(statusCode: 206, headers: baseHeaders, body: chunk)
        }
    }

    // MARK: - Off-Main-Thread Local WebBundle Serving (RFC 9110 Range 206 + Zero Full-File RAM Probes)

    private func serveBundledAsset(for urlSchemeTask: any WKURLSchemeTask, requestURL: URL) {
        guard let bundleRoot = bundleRootURL else {
            deliverLocalPayload(
                LocalSchemePayload(
                    statusCode: 500,
                    headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache"],
                    body: Data("WebBundle resource missing from app bundle.".utf8)
                ),
                to: urlSchemeTask,
                url: requestURL
            )
            return
        }

        let rawPath = requestURL.path
        let normalizedPath: String
        if rawPath.isEmpty || rawPath == "/" {
            normalizedPath = "index.html"
        } else {
            let stripped = String(rawPath.drop(while: { $0 == "/" }))
            normalizedPath = stripped.isEmpty ? "index.html" : stripped
        }
        let rangeHeader = urlSchemeTask.request.value(forHTTPHeaderField: "Range")

        // Fast synchronous cache hit (0 disk syscalls, 0 actor hops, full RFC 9110 Range support!).
        if let cached = assetCache.withLock({ $0[normalizedPath] }) {
            let payload = Self.makeRangeAwarePayload(
                data: cached.data,
                mimeType: cached.mimeType,
                cacheControl: cached.cacheControl,
                rangeHeader: rangeHeader,
                allowOrigin: Self.appOrigin
            )
            deliverLocalPayload(payload, to: urlSchemeTask, url: requestURL)
            return
        }

        // Cache miss: pin non-Sendable WKURLSchemeTask on @MainActor and read disk/slice on I/O queue.
        let schemeID = ObjectIdentifier(urlSchemeTask as AnyObject)
        pendingLocalTasks[schemeID] = urlSchemeTask
        let cache = assetCache
        let maxCached = Self.maxCachedAssetBytes

        localIOQueue.async { [weak self] in
            let payload = Self.loadBundledAssetOffMain(
                bundleRoot: bundleRoot,
                relativePath: normalizedPath,
                rangeHeader: rangeHeader,
                cache: cache,
                maxCachedBytes: maxCached
            )
            Task { @MainActor [weak self] in
                guard let self,
                      let liveTask = self.pendingLocalTasks.removeValue(forKey: schemeID) else {
                    return
                }
                self.deliverLocalPayload(payload, to: liveTask, url: requestURL)
            }
        }
    }

    nonisolated private static func readFileSlice(
        at fileURL: URL,
        offset: Int,
        length: Int
    ) -> Data? {
        guard offset >= 0, length >= 0 else { return nil }
        if length == 0 { return Data() }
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

    enum ResolvedAssetOutcome: Sendable {
        case file(URL)
        case forbidden
        case notFound
    }

    /// Resolves a bundled asset path with strict symlink containment (`resolvingSymlinksInPath()`)
    /// and explicit `FileManager.default.fileExists(atPath:isDirectory:)` handling (`MW-095`):
    /// - Any traversal or symlink escaping `bundleRoot` returns `.forbidden` (HTTP 403).
    /// - Any non-root directory returns `.notFound` (HTTP 404, never HTTP 500).
    /// - Bundle root `/` resolves `index.html` only after verifying symlink containment & non-directory status.
    nonisolated static func resolveBundledAssetURL(
        bundleRoot: URL,
        relativePath: String
    ) -> ResolvedAssetOutcome {
        let resolvedRoot = bundleRoot.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = resolvedRoot.path.hasSuffix("/") ? resolvedRoot.path : resolvedRoot.path + "/"
        let candidateURL = resolvedRoot.appendingPathComponent(relativePath)
            .resolvingSymlinksInPath()
            .standardizedFileURL

        guard candidateURL.path == resolvedRoot.path || candidateURL.path.hasPrefix(rootPrefix) else {
            return .forbidden
        }

        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: candidateURL.path, isDirectory: &isDirectory) else {
            return .notFound
        }

        if isDirectory.boolValue {
            guard candidateURL.path == resolvedRoot.path else {
                return .notFound
            }
            let rootIndexURL = resolvedRoot.appendingPathComponent("index.html")
                .resolvingSymlinksInPath()
                .standardizedFileURL
            guard rootIndexURL.path.hasPrefix(rootPrefix) else {
                return .forbidden
            }
            var indexIsDirectory: ObjCBool = false
            guard FileManager.default.fileExists(atPath: rootIndexURL.path, isDirectory: &indexIsDirectory),
                  !indexIsDirectory.boolValue else {
                return .notFound
            }
            return .file(rootIndexURL)
        }

        return .file(candidateURL)
    }

    /// Applies security headers (including strict FastAPI-parity CSP on HTML documents) to local responses.
    nonisolated private static func applyDocumentSecurityHeaders(
        to headers: inout [String: String],
        mimeType: String
    ) {
        headers["X-Content-Type-Options"] = "nosniff"
        if mimeType.lowercased().hasPrefix("text/html") {
            headers["Content-Security-Policy"] = Self.htmlContentSecurityPolicy
            headers["Referrer-Policy"] = "no-referrer"
        }
    }

    /// Testable entry point wrapping `loadBundledAssetOffMain` with an ephemeral cache lock.
    nonisolated static func loadBundledAsset(
        bundleRoot: URL,
        relativePath: String,
        rangeHeader: String? = nil
    ) -> LocalSchemePayload {
        let ephemeralCache = OSAllocatedUnfairLock<[String: CachedBundleAsset]>(initialState: [:])
        return loadBundledAssetOffMain(
            bundleRoot: bundleRoot,
            relativePath: relativePath,
            rangeHeader: rangeHeader,
            cache: ephemeralCache,
            maxCachedBytes: Self.maxCachedAssetBytes
        )
    }

    nonisolated private static func loadBundledAssetOffMain(
        bundleRoot: URL,
        relativePath: String,
        rangeHeader: String?,
        cache: OSAllocatedUnfairLock<[String: CachedBundleAsset]>,
        maxCachedBytes: Int
    ) -> LocalSchemePayload {
        let targetFileURL: URL
        switch resolveBundledAssetURL(bundleRoot: bundleRoot, relativePath: relativePath) {
        case .forbidden:
            return LocalSchemePayload(
                statusCode: 403,
                headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache"],
                body: Data("Forbidden".utf8)
            )
        case .notFound:
            return LocalSchemePayload(
                statusCode: 404,
                headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache"],
                body: Data("Not Found".utf8)
            )
        case let .file(resolvedFileURL):
            targetFileURL = resolvedFileURL
        }

        let mime = mimeType(for: targetFileURL.pathExtension)
        // Always serve bundled local assets with `no-cache` so IPA upgrades immediately load updated
        // `native_bridge.mjs` / `app.mjs` / `app.css` without 1-year stale disk caches; in-process
        // `assetCache` (up to 2 MB per file) still delivers hot RAM hits within the active app session.
        let cacheControl = "no-cache"

        // Inspect size via stat() first so Range probes (`bytes=0-1`) NEVER load full media files into RAM (`MW-046`).
        let fileSize: Int? = (try? FileManager.default.attributesOfItem(atPath: targetFileURL.path)[.size] as? NSNumber)?.intValue
        if let total = fileSize,
           let parsedRange = parseByteRange(rangeHeader: rangeHeader, total: total) {
            var rangeHeaders: [String: String] = [
                "Content-Type": mime,
                "Accept-Ranges": "bytes",
                "Cache-Control": cacheControl,
                "Access-Control-Allow-Origin": Self.appOrigin,
            ]
            applyDocumentSecurityHeaders(to: &rangeHeaders, mimeType: mime)
            switch parsedRange {
            case .unsatisfiable:
                rangeHeaders["Content-Range"] = "bytes */\(total)"
                rangeHeaders["Content-Length"] = "0"
                return LocalSchemePayload(statusCode: 416, headers: rangeHeaders, body: Data())
            case let .slice(start, end):
                let length = end - start + 1
                guard let slice = readFileSlice(at: targetFileURL, offset: start, length: length) else {
                    return LocalSchemePayload(
                        statusCode: 500,
                        headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache"],
                        body: Data("Failed to read bundled asset range.".utf8)
                    )
                }
                rangeHeaders["Content-Range"] = "bytes \(start)-\(end)/\(total)"
                rangeHeaders["Content-Length"] = "\(slice.count)"
                return LocalSchemePayload(statusCode: 206, headers: rangeHeaders, body: slice)
            }
        }

        guard let fileData = try? Data(contentsOf: targetFileURL, options: [.mappedIfSafe]) else {
            return LocalSchemePayload(
                statusCode: 500,
                headers: ["Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-cache"],
                body: Data("Failed to read bundled asset.".utf8)
            )
        }

        if fileData.count <= maxCachedBytes {
            let entry = CachedBundleAsset(data: fileData, mimeType: mime, cacheControl: cacheControl)
            cache.withLock { dict in
                dict[relativePath] = entry
            }
        }

        return makeRangeAwarePayload(
            data: fileData,
            mimeType: mime,
            cacheControl: cacheControl,
            rangeHeader: rangeHeader,
            allowOrigin: Self.appOrigin
        )
    }

    private func deliverLocalPayload(
        _ payload: LocalSchemePayload,
        to urlSchemeTask: any WKURLSchemeTask,
        url: URL
    ) {
        let schemeID = ObjectIdentifier(urlSchemeTask as AnyObject)
        guard !stoppedLocalTaskIDs.contains(schemeID) else {
            stoppedLocalTaskIDs.remove(schemeID)
            return
        }
        activeLocalDeliveryIDs.insert(schemeID)
        defer {
            activeLocalDeliveryIDs.remove(schemeID)
            stoppedLocalTaskIDs.remove(schemeID)
        }

        if let response = HTTPURLResponse(
            url: url,
            statusCode: payload.statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: payload.headers
        ) {
            urlSchemeTask.didReceive(response)
            guard !stoppedLocalTaskIDs.contains(schemeID) else { return }
            if !payload.body.isEmpty {
                urlSchemeTask.didReceive(payload.body)
                guard !stoppedLocalTaskIDs.contains(schemeID) else { return }
            }
            urlSchemeTask.didFinish()
        } else {
            guard !stoppedLocalTaskIDs.contains(schemeID) else { return }
            urlSchemeTask.didFailWithError(URLError(.cannotParseResponse))
        }
    }

    private enum ParsedByteRange: Sendable {
        case slice(start: Int, end: Int)
        case unsatisfiable
    }

    nonisolated private static func parseByteRange(rangeHeader: String?, total: Int) -> ParsedByteRange? {
        guard let rangeHeader = rangeHeader?.trimmingCharacters(in: .whitespacesAndNewlines),
              rangeHeader.lowercased().hasPrefix("bytes="),
              total > 0 else {
            return nil
        }

        let spec = String(rangeHeader.dropFirst(6)).split(separator: ",").first.map(String.init) ?? ""
        let parts = spec.split(separator: "-", omittingEmptySubsequences: false).map(String.init)
        guard parts.count == 2 else {
            return nil
        }

        let start: Int
        let end: Int
        if parts[0].isEmpty {
            guard let suffixLen = Int(parts[1]), suffixLen > 0 else {
                return .unsatisfiable
            }
            start = max(0, total - suffixLen)
            end = total - 1
        } else {
            guard let parsedStart = Int(parts[0]), parsedStart >= 0 else {
                return .unsatisfiable
            }
            start = parsedStart
            if parts[1].isEmpty {
                end = total - 1
            } else if let parsedEnd = Int(parts[1]) {
                end = min(parsedEnd, total - 1)
            } else {
                return .unsatisfiable
            }
        }

        guard start < total && start <= end else {
            return .unsatisfiable
        }
        return .slice(start: start, end: end)
    }

    /// Slices an in-memory media buffer per RFC 9110 `Range: bytes=start-end` (`206` / `416` / `200`).
    nonisolated static func makeRangeAwarePayload(
        data: Data,
        mimeType: String,
        cacheControl: String,
        rangeHeader: String?,
        allowOrigin: String? = nil
    ) -> LocalSchemePayload {
        let total = data.count
        var baseHeaders: [String: String] = [
            "Content-Type": mimeType,
            "Accept-Ranges": "bytes",
            "Cache-Control": cacheControl,
            "Access-Control-Allow-Origin": allowOrigin ?? Self.appOrigin,
        ]
        applyDocumentSecurityHeaders(to: &baseHeaders, mimeType: mimeType)

        guard let parsed = parseByteRange(rangeHeader: rangeHeader, total: total) else {
            baseHeaders["Content-Length"] = "\(total)"
            return LocalSchemePayload(statusCode: 200, headers: baseHeaders, body: data)
        }

        switch parsed {
        case .unsatisfiable:
            baseHeaders["Content-Range"] = "bytes */\(total)"
            baseHeaders["Content-Length"] = "0"
            return LocalSchemePayload(statusCode: 416, headers: baseHeaders, body: Data())
        case let .slice(start, end):
            let slice = data.subdata(in: start..<(end + 1))
            baseHeaders["Content-Range"] = "bytes \(start)-\(end)/\(total)"
            baseHeaders["Content-Length"] = "\(slice.count)"
            return LocalSchemePayload(statusCode: 206, headers: baseHeaders, body: slice)
        }
    }

    // MARK: - Upstream API & SSE Streaming Proxy (Off-Main Body Drain + Bounded Disk Upload)

    fileprivate struct BuiltUpstreamRequest: Sendable {
        let request: URLRequest
        let isEventStream: Bool
        let uploadFileURL: URL?
        let mediaSliceCacheKey: String?
    }

    nonisolated static func isMaterialMediaPath(_ path: String) -> Bool {
        let pathLower = path.lowercased()
        return pathLower.hasPrefix("/v1/materials/") && pathLower.hasSuffix("/media")
    }

    nonisolated static func isCacheableMaterialMediaRequest(_ request: URLRequest, targetURL: URL) -> Bool {
        let method = (request.httpMethod ?? "GET").uppercased()
        return method == "GET" && isMaterialMediaPath(targetURL.path)
    }

    nonisolated static func isAuthResetOrLogoutRequest(method: String?, path: String) -> Bool {
        let normalizedPath = path.lowercased()
        let upperMethod = (method ?? "GET").uppercased()
        if normalizedPath == "/v1/auth/logout"
            || normalizedPath == "/v1/auth/revoke"
            || normalizedPath == "/v1/me/reset"
            || normalizedPath == "/v1/account/delete" {
            return true
        }
        if upperMethod == "DELETE"
            && (normalizedPath == "/v1/me" || normalizedPath == "/v1/account" || normalizedPath == "/v1/me/account") {
            return true
        }
        return false
    }

    nonisolated private static func makeMediaSliceCacheKey(for request: URLRequest, targetURL: URL) -> String {
        let authHeader = (request.value(forHTTPHeaderField: "Authorization") ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let query = targetURL.query ?? ""
        return "\(authHeader.hashValue)|\(targetURL.path)|\(query)"
    }

    /// Parses `Content-Range: bytes 0-<end>/<total>` and returns `<total>` ONLY when the response covers the
    /// complete asset from byte `0` through `total - 1` (`Part II #11`).
    nonisolated private static func parseFullAssetContentRangeTotal(_ headers: [String: String]) -> Int? {
        guard let raw = headers.first(where: { $0.key.lowercased() == "content-range" })?.value else {
            return nil
        }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard trimmed.hasPrefix("bytes ") else { return nil }
        let spec = String(trimmed.dropFirst(6))
        let slashParts = spec.split(separator: "/", maxSplits: 1).map(String.init)
        guard slashParts.count == 2,
              let total = Int(slashParts[1]),
              total > 0 else {
            return nil
        }
        let rangeParts = slashParts[0].split(separator: "-", maxSplits: 1).map(String.init)
        guard rangeParts.count == 2,
              let start = Int(rangeParts[0]),
              let end = Int(rangeParts[1]),
              start == 0,
              end == total - 1 else {
            return nil
        }
        return total
    }

    private func startUpstreamProxy(for urlSchemeTask: any WKURLSchemeTask, requestURL: URL) {
        guard let targetURL = Self.buildUpstreamURL(for: requestURL, baseURL: config.apiBaseURL) else {
            urlSchemeTask.didFailWithError(URLError(.badURL))
            return
        }

        let reqSnapshot: URLRequest = urlSchemeTask.request
        if Self.isAuthResetOrLogoutRequest(method: reqSnapshot.httpMethod, path: requestURL.path) {
            clearEphemeralMediaCache()
        }

        // Fast `<0.1ms` RAM-only Range slice hit for repeated WebKit AVPlayer `/v1/materials/.../media` polls (`Part II #11`).
        if Self.isCacheableMaterialMediaRequest(reqSnapshot, targetURL: targetURL) {
            let mediaKey = Self.makeMediaSliceCacheKey(for: reqSnapshot, targetURL: targetURL)
            let nowUptime = ProcessInfo.processInfo.systemUptime
            if let cachedSlice = mediaSliceCache.withLock({ $0.lookup(key: mediaKey, nowUptime: nowUptime) }) {
                let rangeHeader = reqSnapshot.value(forHTTPHeaderField: "Range")
                let payload = Self.makeRangeAwarePayload(
                    data: cachedSlice.data,
                    mimeType: cachedSlice.mimeType,
                    cacheControl: "private, max-age=60",
                    rangeHeader: rangeHeader,
                    allowOrigin: Self.appOrigin
                )
                deliverLocalPayload(payload, to: urlSchemeTask, url: requestURL)
                return
            }
        }

        let hasLargeInlineBody = (reqSnapshot.httpBody?.count ?? 0) > Self.maxInMemoryBodyBytes
        if (reqSnapshot.httpBody == nil && reqSnapshot.httpBodyStream != nil) || hasLargeInlineBody {
            // Pin non-Sendable WKURLSchemeTask on @MainActor; drain stream or spill large upload off-main!
            let schemeID = ObjectIdentifier(urlSchemeTask as AnyObject)
            pendingProxyPreTasks[schemeID] = urlSchemeTask
            localIOQueue.async { [weak self] in
                guard let built = Self.buildUpstreamRequestPayload(from: reqSnapshot, targetURL: targetURL) else {
                    Task { @MainActor [weak self] in
                        guard let self,
                              let liveTask = self.pendingProxyPreTasks.removeValue(forKey: schemeID) else {
                            return
                        }
                        liveTask.didFailWithError(URLError(.cannotOpenFile))
                    }
                    return
                }
                Task { @MainActor [weak self] in
                    guard let self,
                          let liveTask = self.pendingProxyPreTasks.removeValue(forKey: schemeID) else {
                        if let tempURL = built.uploadFileURL {
                            try? FileManager.default.removeItem(at: tempURL)
                        }
                        return
                    }
                    self.launchUpstreamDataTask(
                        builtRequest: built,
                        for: liveTask,
                        originalURL: requestURL
                    )
                }
            }
            return
        }

        guard let built = Self.buildUpstreamRequestPayload(from: reqSnapshot, targetURL: targetURL) else {
            urlSchemeTask.didFailWithError(URLError(.cannotOpenFile))
            return
        }
        launchUpstreamDataTask(
            builtRequest: built,
            for: urlSchemeTask,
            originalURL: requestURL
        )
    }

    nonisolated private static func isSafeToAutoRetry(
        _ request: URLRequest,
        isEventStream: Bool,
        hasUploadFile: Bool
    ) -> Bool {
        if isEventStream || hasUploadFile {
            return false
        }
        let method = (request.httpMethod ?? "GET").uppercased()
        if method == "GET" || method == "HEAD" {
            return true
        }
        if let idem = request.value(forHTTPHeaderField: "Idempotency-Key"),
           !idem.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           (request.httpBody?.count ?? 0) <= 256 * 1024 {
            return true
        }
        return false
    }

    private func launchUpstreamDataTask(
        builtRequest: BuiltUpstreamRequest,
        for urlSchemeTask: any WKURLSchemeTask,
        originalURL: URL
    ) {
        let targetSession = builtRequest.isEventStream ? sessionHolder.sseSession : sessionHolder.session
        guard let session = targetSession else {
            if let tempURL = builtRequest.uploadFileURL {
                try? FileManager.default.removeItem(at: tempURL)
            }
            urlSchemeTask.didFailWithError(URLError(.cancelled))
            return
        }

        let dataTask: URLSessionDataTask
        if let uploadFileURL = builtRequest.uploadFileURL {
            // Stream large uploads (> 1 MB) directly from Class A temp file to prevent 4-5x Data RAM spikes (`MW-042`).
            dataTask = session.uploadTask(with: builtRequest.request, fromFile: uploadFileURL)
        } else {
            dataTask = session.dataTask(with: builtRequest.request)
        }

        let schemeID = ObjectIdentifier(urlSchemeTask as AnyObject)
        let taskKey = SessionTaskKey(
            sessionID: ObjectIdentifier(session),
            taskIdentifier: dataTask.taskIdentifier
        )
        let retryCandidate: URLRequest? = Self.isSafeToAutoRetry(
            builtRequest.request,
            isEventStream: builtRequest.isEventStream,
            hasUploadFile: builtRequest.uploadFileURL != nil
        ) ? builtRequest.request : nil

        lock.lock()
        stoppedTasks.remove(schemeID)
        receivedResponseTasks.remove(schemeID)
        activeTasks[schemeID] = dataTask
        activeTaskKeys[schemeID] = taskKey
        schemeTasksByDataTask[taskKey] = urlSchemeTask
        schemeTaskIDsByDataTask[taskKey] = schemeID
        originalURLsByDataTask[taskKey] = originalURL
        if let retryCandidate {
            upstreamRequestsByDataTask[taskKey] = retryCandidate
        }
        if let uploadFileURL = builtRequest.uploadFileURL {
            uploadTempFilesByDataTask[taskKey] = uploadFileURL
        }
        if let mediaKey = builtRequest.mediaSliceCacheKey {
            inFlightMediaAssemblers[taskKey] = InFlightMediaAssembly(
                cacheKey: mediaKey,
                mimeType: "audio/mp4",
                expectedFullTotalBytes: nil,
                isEligible: false,
                buffer: Data()
            )
        }
        lock.unlock()

        dataTask.resume()
    }

    // MARK: - URLSessionDataDelegate Handlers (MainActor)

    fileprivate func handleDidReceive(
        responseSnapshot: UpstreamResponseSnapshot,
        forTaskKey taskKey: SessionTaskKey
    ) -> URLSession.ResponseDisposition {
        let schemeTask: (any WKURLSchemeTask)?
        let originalURL: URL?
        let capturedSchemeID: ObjectIdentifier?

        lock.lock()
        if let schemeID = schemeTaskIDsByDataTask[taskKey],
           !stoppedTasks.contains(schemeID),
           activeTasks[schemeID] != nil,
           let task = schemeTasksByDataTask[taskKey] {
            receivedResponseTasks.insert(schemeID)
            schemeTask = task
            originalURL = originalURLsByDataTask[taskKey]
            capturedSchemeID = schemeID
            if var assembly = inFlightMediaAssemblers[taskKey] {
                let resolvedMime = responseSnapshot.mimeType
                    ?? responseSnapshot.headers.first(where: { $0.key.lowercased() == "content-type" })?.value
                    ?? "audio/mp4"
                assembly.mimeType = resolvedMime
                if responseSnapshot.statusCode == 200 {
                    assembly.isEligible = true
                    assembly.expectedFullTotalBytes = nil
                    assembly.buffer.removeAll(keepingCapacity: false)
                } else if responseSnapshot.statusCode == 206,
                          let fullTotal = Self.parseFullAssetContentRangeTotal(responseSnapshot.headers),
                          fullTotal <= Self.maxSingleMediaSliceCacheBytes {
                    assembly.isEligible = true
                    assembly.expectedFullTotalBytes = fullTotal
                    assembly.buffer = Data()
                    assembly.buffer.reserveCapacity(fullTotal)
                } else {
                    assembly.isEligible = false
                    assembly.buffer.removeAll(keepingCapacity: false)
                }
                inFlightMediaAssemblers[taskKey] = assembly
            }
        } else {
            schemeTask = nil
            originalURL = nil
            capturedSchemeID = nil
            inFlightMediaAssemblers.removeValue(forKey: taskKey)
        }
        lock.unlock()

        guard let schemeTask, let originalURL, let capturedSchemeID else {
            return .cancel
        }

        let proxyResponse: URLResponse
        if responseSnapshot.isHTTP {
            proxyResponse = HTTPURLResponse(
                url: originalURL,
                statusCode: responseSnapshot.statusCode,
                httpVersion: "HTTP/1.1",
                headerFields: responseSnapshot.headers
            ) ?? URLResponse(
                url: originalURL,
                mimeType: responseSnapshot.mimeType,
                expectedContentLength: -1,
                textEncodingName: responseSnapshot.textEncodingName
            )
        } else {
            proxyResponse = URLResponse(
                url: originalURL,
                mimeType: responseSnapshot.mimeType,
                expectedContentLength: responseSnapshot.expectedContentLength,
                textEncodingName: responseSnapshot.textEncodingName
            )
        }

        schemeTask.didReceive(proxyResponse)

        // Guard against re-entrant `webView(_:stop:)` triggered synchronously inside `didReceive(response)`.
        lock.lock()
        let stoppedDuringCallback = stoppedTasks.contains(capturedSchemeID) || activeTasks[capturedSchemeID] == nil
        lock.unlock()
        return stoppedDuringCallback ? .cancel : .allow
    }

    fileprivate func handleDidReceive(data: Data, forTaskKey taskKey: SessionTaskKey) {
        guard !data.isEmpty else { return }

        let schemeTask: (any WKURLSchemeTask)?
        lock.lock()
        if let schemeID = schemeTaskIDsByDataTask[taskKey],
           !stoppedTasks.contains(schemeID),
           activeTasks[schemeID] != nil,
           receivedResponseTasks.contains(schemeID) {
            schemeTask = schemeTasksByDataTask[taskKey]
            if var assembly = inFlightMediaAssemblers[taskKey], assembly.isEligible {
                if assembly.buffer.count + data.count <= Self.maxSingleMediaSliceCacheBytes {
                    assembly.buffer.append(data)
                    inFlightMediaAssemblers[taskKey] = assembly
                } else {
                    inFlightMediaAssemblers.removeValue(forKey: taskKey)
                }
            }
        } else {
            schemeTask = nil
            inFlightMediaAssemblers.removeValue(forKey: taskKey)
        }
        lock.unlock()

        schemeTask?.didReceive(data)
    }

    fileprivate func handleDidComplete(taskKey: SessionTaskKey, error: Error?) {
        let schemeTask: (any WKURLSchemeTask)?
        let wasStopped: Bool
        let hadReceivedResponse: Bool
        let savedOriginalURL: URL?
        let savedRequest: URLRequest?
        let uploadTempFileToDelete: URL?
        let completedAssembly: InFlightMediaAssembly?
        let shouldRetryConnectionLost: Bool

        lock.lock()
        let schemeID = schemeTaskIDsByDataTask.removeValue(forKey: taskKey)
        savedOriginalURL = originalURLsByDataTask.removeValue(forKey: taskKey)
        savedRequest = upstreamRequestsByDataTask.removeValue(forKey: taskKey)
        uploadTempFileToDelete = uploadTempFilesByDataTask.removeValue(forKey: taskKey)
        completedAssembly = inFlightMediaAssemblers.removeValue(forKey: taskKey)
        let candidateTask = schemeTasksByDataTask.removeValue(forKey: taskKey)
        if let schemeID {
            wasStopped = stoppedTasks.remove(schemeID) != nil
            activeTasks.removeValue(forKey: schemeID)
            activeTaskKeys.removeValue(forKey: schemeID)
            hadReceivedResponse = receivedResponseTasks.remove(schemeID) != nil
            let isRetryableConnErr: Bool
            if let urlErr = error as? URLError {
                isRetryableConnErr = urlErr.code == .networkConnectionLost || urlErr.code == .cannotConnectToHost
            } else {
                isRetryableConnErr = false
            }
            if !wasStopped && !hadReceivedResponse && isRetryableConnErr
                && savedRequest != nil && savedOriginalURL != nil
                && !retriedSchemeTasks.contains(schemeID) {
                retriedSchemeTasks.insert(schemeID)
                shouldRetryConnectionLost = true
            } else {
                retriedSchemeTasks.remove(schemeID)
                shouldRetryConnectionLost = false
            }
        } else {
            wasStopped = true
            hadReceivedResponse = false
            shouldRetryConnectionLost = false
        }
        schemeTask = wasStopped ? nil : candidateTask
        lock.unlock()

        if let uploadTempFileToDelete {
            try? FileManager.default.removeItem(at: uploadTempFileToDelete)
        }

        if error == nil,
           !wasStopped,
           let assembly = completedAssembly,
           assembly.isEligible,
           !assembly.buffer.isEmpty,
           (assembly.expectedFullTotalBytes == nil || assembly.buffer.count == assembly.expectedFullTotalBytes) {
            let nowUptime = ProcessInfo.processInfo.systemUptime
            let entry = CachedMediaSliceEntry(
                data: assembly.buffer,
                mimeType: assembly.mimeType,
                expiresAtUptime: nowUptime + Self.ephemeralMediaSliceTTLSeconds
            )
            let maxBytes = Self.ephemeralMediaCacheMemoryBytes
            mediaSliceCache.withLock { store in
                store.insert(
                    key: assembly.cacheKey,
                    entry: entry,
                    maxTotalBytes: maxBytes,
                    nowUptime: nowUptime
                )
            }
        }

        guard let schemeTask else {
            return
        }

        if shouldRetryConnectionLost, let retryRequest = savedRequest, let retryURL = savedOriginalURL {
            launchUpstreamDataTask(
                builtRequest: BuiltUpstreamRequest(
                    request: retryRequest,
                    isEventStream: false,
                    uploadFileURL: nil,
                    mediaSliceCacheKey: completedAssembly?.cacheKey
                ),
                for: schemeTask,
                originalURL: retryURL
            )
            return
        }

        if let error {
            schemeTask.didFailWithError(error)
        } else {
            schemeTask.didFinish()
        }
    }

    // MARK: - Pure Request/Response & MIME Helpers

    nonisolated static func isSameOrigin(_ lhs: URL, _ rhs: URL) -> Bool {
        guard let ls = lhs.scheme?.lowercased(),
              let rs = rhs.scheme?.lowercased(),
              ls == rs,
              let lh = lhs.host?.lowercased(),
              let rh = rhs.host?.lowercased(),
              !lh.isEmpty,
              lh == rh else {
            return false
        }
        let defaultPort: (String) -> Int? = { scheme in
            switch scheme {
            case "https": return 443
            case "http": return 80
            default: return nil
            }
        }
        let lp = lhs.port ?? defaultPort(ls)
        let rp = rhs.port ?? defaultPort(rs)
        return lp == rp
    }

    nonisolated static func shouldProxy(path: String) -> Bool {
        return path == "/v1"
            || path.hasPrefix("/v1/")
            || path == "/healthz"
            || path == "/readyz"
            || path.hasPrefix("/api/")
            || path.hasPrefix("/dev/")
    }

    nonisolated static func buildUpstreamURL(for requestURL: URL, baseURL: URL) -> URL? {
        guard var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false) else {
            return nil
        }
        var basePath = components.path
        while basePath.hasSuffix("/") {
            basePath.removeLast()
        }
        let incomingPath = requestURL.path.hasPrefix("/") ? requestURL.path : "/" + requestURL.path
        components.path = basePath + incomingPath
        components.percentEncodedQuery = URLComponents(
            url: requestURL,
            resolvingAgainstBaseURL: false
        )?.percentEncodedQuery
        return components.url
    }

    /// Ordered health probe URLs: `/readyz` FIRST (compatible with Cloud Run GFE which intercepts
    /// `/healthz` with HTTP 404), followed by `/healthz` for guarded legacy/local fallback only.
    nonisolated static func healthProbeURLs(for baseURL: URL) -> [URL] {
        var urls: [URL] = []
        if let ready = buildUpstreamURL(for: URL(string: "mindweave://app/readyz")!, baseURL: baseURL) {
            urls.append(ready)
        }
        if let health = buildUpstreamURL(for: URL(string: "mindweave://app/healthz")!, baseURL: baseURL) {
            urls.append(health)
        }
        return urls
    }

    /// Returns true ONLY when `/readyz` did not return 2xx on a non-Cloud-Run target (e.g. legacy/local backend).
    /// Cloud Run (`*.run.app`) reserves `/healthz` on Google Frontend and always returns 404, so never fall back there.
    nonisolated static func shouldFallbackToHealthz(readyzStatusCode: Int, baseURL: URL) -> Bool {
        if (200...299).contains(readyzStatusCode) {
            return false
        }
        let host = (baseURL.host ?? "").lowercased()
        if host.hasSuffix(".run.app") {
            return false
        }
        let isLocalTarget = host == "localhost"
            || host == "127.0.0.1"
            || host == "::1"
            || host.hasSuffix(".local")
            || host.hasPrefix("10.")
            || host.hasPrefix("192.168.")
            || host.hasPrefix("172.")
        return readyzStatusCode == 404 || isLocalTarget
    }

    private nonisolated static let maxInMemoryBodyBytes = 1 * 1024 * 1024 // 1 MB in-memory cap before spilling to disk
    private nonisolated static let maxUploadBodyBytes = 50 * 1024 * 1024  // 50 MB hard cap

    nonisolated static func isEventStreamRequest(pathLower: String, acceptHeader: String?) -> Bool {
        if pathLower.hasSuffix("/chat/stream") || pathLower.hasSuffix("/events") {
            return true
        }
        if let acceptHeader, acceptHeader.lowercased().contains("text/event-stream") {
            return true
        }
        return false
    }

    nonisolated static func buildUpstreamRequest(from originalRequest: URLRequest, targetURL: URL) -> URLRequest? {
        guard let built = buildUpstreamRequestPayload(from: originalRequest, targetURL: targetURL) else {
            return nil
        }
        if let tempURL = built.uploadFileURL {
            // Backwards-compatible helper: clean temp file if caller only consumes `URLRequest`.
            var copy = built.request
            copy.httpBody = try? Data(contentsOf: tempURL, options: [.mappedIfSafe])
            try? FileManager.default.removeItem(at: tempURL)
            return copy
        }
        return built.request
    }

    nonisolated fileprivate static func buildUpstreamRequestPayload(
        from originalRequest: URLRequest,
        targetURL: URL
    ) -> BuiltUpstreamRequest? {
        var upstream = URLRequest(url: targetURL)
        upstream.httpMethod = originalRequest.httpMethod ?? "GET"
        let isCacheableMedia = isCacheableMaterialMediaRequest(originalRequest, targetURL: targetURL)
        upstream.cachePolicy = isCacheableMedia ? .useProtocolCachePolicy : .reloadIgnoringLocalCacheData

        let skippedRequestHeaders: Set<String> = [
            "host",
            "origin",
            "referer",
            "connection",
            "content-length",
            "transfer-encoding",
            "accept-encoding",
        ]

        var hasClientPlatform = false
        var hasRangeOrMediaHeader = false
        var acceptHeaderValue: String?
        let pathLower = targetURL.path.lowercased()
        let isBinaryMediaEndpoint = pathLower.hasSuffix("/audio")
            || pathLower.hasSuffix("/media")
            || pathLower.hasSuffix("/download")
            || pathLower.hasSuffix("/wallpaper")
            || pathLower.hasSuffix("/photo")

        if let headers = originalRequest.allHTTPHeaderFields {
            for (name, value) in headers {
                let lower = name.lowercased()
                if skippedRequestHeaders.contains(lower) {
                    continue
                }
                if lower == "x-client-platform" {
                    hasClientPlatform = true
                }
                if lower == "accept" {
                    acceptHeaderValue = value
                }
                if lower == "range" || lower == "if-range" {
                    hasRangeOrMediaHeader = true
                }
                upstream.setValue(value, forHTTPHeaderField: name)
            }
        }

        let acceptsEventStream = isEventStreamRequest(pathLower: pathLower, acceptHeader: acceptHeaderValue)

        if !hasClientPlatform {
            upstream.setValue("ios-wkwebview", forHTTPHeaderField: "X-Client-Platform")
        }

        // Force `Accept-Encoding: identity` for SSE, binary media endpoints, and ANY `Range`/`If-Range`
        // request so URLSession auto-gzip never strips `Content-Length` or breaks `206 Partial Content` (`MW-046`).
        if acceptsEventStream || isBinaryMediaEndpoint || hasRangeOrMediaHeader {
            upstream.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        }

        if acceptsEventStream {
            upstream.timeoutInterval = 300
        } else {
            upstream.timeoutInterval = 60
        }

        var uploadFileURL: URL?
        switch extractBodyData(from: originalRequest) {
        case .none:
            break
        case .data(let bodyData):
            upstream.httpBody = bodyData
        case .tempFile(let fileURL, let byteCount):
            upstream.setValue("\(byteCount)", forHTTPHeaderField: "Content-Length")
            uploadFileURL = fileURL
        case .failed:
            return nil
        }

        return BuiltUpstreamRequest(
            request: upstream,
            isEventStream: acceptsEventStream,
            uploadFileURL: uploadFileURL,
            mediaSliceCacheKey: isCacheableMedia ? makeMediaSliceCacheKey(for: upstream, targetURL: targetURL) : nil
        )
    }

    private enum ExtractedBody: Sendable {
        case none
        case data(Data)
        case tempFile(URL, Int)
        case failed
    }

    nonisolated private static func createProtectedUploadTempFile() -> (URL, FileHandle)? {
        let tempURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("mw-upload-\(UUID().uuidString).tmp", isDirectory: false)
        guard FileManager.default.createFile(
            atPath: tempURL.path,
            contents: nil,
            attributes: [.protectionKey: FileProtectionType.complete]
        ) else {
            return nil
        }
        var mutableURL = tempURL
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? mutableURL.setResourceValues(values)
        guard let handle = try? FileHandle(forWritingTo: tempURL) else {
            try? FileManager.default.removeItem(at: tempURL)
            return nil
        }
        return (tempURL, handle)
    }

    /// Bounded streaming body reader (`MW-042`):
    /// - Small payloads (`<= 1 MB`) stay in a single compact `Data`.
    /// - Larger photo/audio uploads (`> 1 MB`, hard-capped at `50 MB`) spill directly in 64 KB chunks
    ///   to a Class A protected temporary file (`mw-upload-*.tmp`) streamed via `URLSession.uploadTask(with:fromFile:)`,
    ///   eliminating 4-5x redundant `Data` copies and preventing real-device Jetsam OOM crashes.
    nonisolated private static func extractBodyData(from request: URLRequest) -> ExtractedBody {
        if let body = request.httpBody {
            guard body.count <= maxUploadBodyBytes else { return .failed }
            if body.count <= maxInMemoryBodyBytes {
                return .data(body)
            }
            guard let (tempURL, handle) = createProtectedUploadTempFile() else {
                return .failed
            }
            do {
                try handle.write(contentsOf: body)
                try handle.close()
                return .tempFile(tempURL, body.count)
            } catch {
                try? handle.close()
                try? FileManager.default.removeItem(at: tempURL)
                return .failed
            }
        }

        guard let stream = request.httpBodyStream else {
            return .none
        }
        stream.open()
        defer { stream.close() }

        var smallBuffer = Data()
        var totalBytes = 0
        var spillFileURL: URL?
        var spillHandle: FileHandle?

        let chunkSize = 65_536
        let buffer = UnsafeMutablePointer<UInt8>.allocate(capacity: chunkSize)
        defer { buffer.deallocate() }

        func cleanupSpillOnError() {
            try? spillHandle?.close()
            spillHandle = nil
            if let url = spillFileURL {
                try? FileManager.default.removeItem(at: url)
                spillFileURL = nil
            }
        }

        // Drain strictly until EOF (`0`) or error (`< 0`); NEVER rely on `stream.hasBytesAvailable` (`MW-042`).
        while true {
            let bytesRead = stream.read(buffer, maxLength: chunkSize)
            if bytesRead > 0 {
                if totalBytes + bytesRead > maxUploadBodyBytes {
                    cleanupSpillOnError()
                    return .failed
                }
                totalBytes += bytesRead
                if let handle = spillHandle {
                    let chunkView = Data(
                        bytesNoCopy: UnsafeMutableRawPointer(buffer),
                        count: bytesRead,
                        deallocator: .none
                    )
                    do {
                        try handle.write(contentsOf: chunkView)
                    } catch {
                        cleanupSpillOnError()
                        return .failed
                    }
                } else if totalBytes <= maxInMemoryBodyBytes {
                    smallBuffer.append(buffer, count: bytesRead)
                } else {
                    guard let (tempURL, handle) = createProtectedUploadTempFile() else {
                        return .failed
                    }
                    spillFileURL = tempURL
                    spillHandle = handle
                    do {
                        if !smallBuffer.isEmpty {
                            try handle.write(contentsOf: smallBuffer)
                            smallBuffer.removeAll(keepingCapacity: false)
                        }
                        let chunkView = Data(
                            bytesNoCopy: UnsafeMutableRawPointer(buffer),
                            count: bytesRead,
                            deallocator: .none
                        )
                        try handle.write(contentsOf: chunkView)
                    } catch {
                        cleanupSpillOnError()
                        return .failed
                    }
                }
            } else if bytesRead == 0 {
                break
            } else {
                cleanupSpillOnError()
                return .failed
            }
        }

        if let handle = spillHandle, let url = spillFileURL {
            do {
                try handle.close()
                return .tempFile(url, totalBytes)
            } catch {
                try? FileManager.default.removeItem(at: url)
                return .failed
            }
        }
        return .data(smallBuffer)
    }

    nonisolated static func filteredResponseHeaders(from httpResponse: HTTPURLResponse) -> [String: String] {
        // URLSession transparently decompresses encoded bodies, so Content-Length must ONLY be
        // stripped when a non-identity Content-Encoding header is present. Preserving Content-Length,
        // Content-Range, and Accept-Ranges on uncompressed audio/* and 206 Partial Content responses
        // keeps iOS CoreMedia seeking intact.
        var hasNonIdentityEncoding = false
        for (rawKey, rawValue) in httpResponse.allHeaderFields {
            guard let key = rawKey as? String, let value = rawValue as? String else {
                continue
            }
            if key.lowercased() == "content-encoding" {
                let normalized = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if !normalized.isEmpty && normalized != "identity" {
                    hasNonIdentityEncoding = true
                }
            }
        }

        var strippedHeaders: Set<String> = [
            "content-encoding",
            "transfer-encoding",
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "te",
            "trailer",
            "upgrade",
        ]
        if hasNonIdentityEncoding {
            strippedHeaders.insert("content-length")
        }

        var result: [String: String] = [:]
        for (rawKey, rawValue) in httpResponse.allHeaderFields {
            guard let key = rawKey as? String, let value = rawValue as? String else {
                continue
            }
            if strippedHeaders.contains(key.lowercased()) {
                continue
            }
            result[key] = value
        }
        return result
    }

    nonisolated static func mimeType(for pathExtension: String) -> String {
        switch pathExtension.lowercased() {
        case "html", "htm":
            return "text/html; charset=utf-8"
        case "js", "mjs":
            return "text/javascript; charset=utf-8"
        case "css":
            return "text/css; charset=utf-8"
        case "webp":
            return "image/webp"
        case "png":
            return "image/png"
        case "svg":
            return "image/svg+xml"
        case "jpg", "jpeg":
            return "image/jpeg"
        case "gif":
            return "image/gif"
        case "heic":
            return "image/heic"
        case "heif":
            return "image/heif"
        case "avif":
            return "image/avif"
        case "ico":
            return "image/x-icon"
        case "webmanifest":
            return "application/manifest+json; charset=utf-8"
        case "json":
            return "application/json; charset=utf-8"
        case "wav":
            return "audio/wav"
        case "webm":
            return "audio/webm"
        case "mp3":
            return "audio/mpeg"
        case "m4a":
            return "audio/mp4"
        case "aac":
            return "audio/aac"
        case "mp4":
            return "video/mp4"
        case "ogg":
            return "audio/ogg"
        case "zip":
            return "application/zip"
        case "pdf":
            return "application/pdf"
        case "wasm":
            return "application/wasm"
        case "woff2":
            return "font/woff2"
        case "woff":
            return "font/woff"
        case "ttf":
            return "font/ttf"
        case "otf":
            return "font/otf"
        case "txt":
            return "text/plain; charset=utf-8"
        default:
            return "application/octet-stream"
        }
    }
}
