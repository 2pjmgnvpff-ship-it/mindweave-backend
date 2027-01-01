import Accelerate
@preconcurrency import AVFoundation
import Foundation
import os
@preconcurrency import Speech

/// Unified capture mode matching MindWeave V2 B4 (inline Cupid dictation, capture orb, Cupid voice orb).
enum NativeSpeechMode: String, Sendable {
    case capture
    case dictation
    case chat
}

/// Strictly `Sendable` configuration payload for starting a native speech session.
struct NativeSpeechStartConfig: Sendable {
    let sessionId: String
    let mode: NativeSpeechMode
    let localeIdentifier: String
    let contextualStrings: [String]
    let recordAudio: Bool
    let maxDurationSec: Double
    let preferOnDevice: Bool
    let useOnDeviceSpeech: Bool
}

/// Sole-ownership wrapper transferring an independently allocated `AVAudioPCMBuffer`
/// across actor / queue boundaries without sharing mutable audio memory.
private final class OwnedPCMBuffer: @unchecked Sendable {
    let buffer: AVAudioPCMBuffer
    init(_ buffer: AVAudioPCMBuffer) {
        self.buffer = buffer
    }
}

/// Fixed-capacity O(1) ring buffer (drop-oldest on overflow, zero array reallocations)
/// transferring raw PCM buffers and scalar RMS measurements off the CoreAudio realtime thread.
private struct FixedRingBuffer<Element: Sendable>: Sendable {
    private var storage: [Element?]
    private var head: Int = 0
    private var count: Int = 0

    let capacity: Int

    init(capacity: Int) {
        let cap = max(1, capacity)
        self.capacity = cap
        self.storage = Array(repeating: nil, count: cap)
    }

    var isEmpty: Bool { count == 0 }

    mutating func pushDropOldest(_ element: Element) {
        if count == capacity {
            storage[head] = element
            head = (head + 1) % capacity
        } else {
            let tail = (head + count) % capacity
            storage[tail] = element
            count += 1
        }
    }

    mutating func pop() -> Element? {
        guard count > 0 else { return nil }
        let elem = storage[head]
        storage[head] = nil
        head = (head + 1) % capacity
        count -= 1
        return elem
    }

    mutating func removeAll() {
        guard count > 0 else { return }
        for idx in 0..<capacity {
            storage[idx] = nil
        }
        head = 0
        count = 0
    }
}

/// Clones a Float32/Int16 PCM buffer into fresh owned memory so off-realtime ASR and `.m4a` encoding
/// never race on CoreAudio's recycled input tap buffer.
private func clonePCMBuffer(_ source: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
    let frameLength = source.frameLength
    guard frameLength > 0,
          let copy = AVAudioPCMBuffer(pcmFormat: source.format, frameCapacity: frameLength) else {
        return nil
    }
    copy.frameLength = frameLength
    let channelCount = Int(source.format.channelCount)
    if let srcFloat = source.floatChannelData, let dstFloat = copy.floatChannelData {
        let byteCount = Int(frameLength) * MemoryLayout<Float>.size
        for ch in 0..<channelCount {
            memcpy(dstFloat[ch], srcFloat[ch], byteCount)
        }
        return copy
    }
    if let srcInt16 = source.int16ChannelData, let dstInt16 = copy.int16ChannelData {
        let byteCount = Int(frameLength) * MemoryLayout<Int16>.size
        for ch in 0..<channelCount {
            memcpy(dstInt16[ch], srcInt16[ch], byteCount)
        }
        return copy
    }
    return nil
}

/// Computes normalized RMS in `[0.0, 1.0]` using Accelerate `vDSP_rmsqv` (stack-only, zero allocations).
private func computeNormalizedRMS(_ buffer: AVAudioPCMBuffer) -> Double {
    let count = vDSP_Length(buffer.frameLength)
    guard count > 0, let channelData = buffer.floatChannelData?[0] else {
        return 0.0
    }
    var rms: Float = 0.0
    vDSP_rmsqv(channelData, 1, &rms, count)
    guard rms.isFinite else { return 0.0 }
    // Voice speech typically spans -50dB..0dB; boost gently for organic ribbon motion.
    let db = 20.0 * log10(max(Double(rms), 1e-6))
    let normalized = (db + 52.0) / 46.0
    return max(0.0, min(1.0, normalized))
}

/// Converts a source PCM buffer into `targetFormat` using dynamic AudioKit#1990 `frameCapacity`
/// sizing so variable CoreAudio callback sizes (1024/4096/4800) never truncate or crash.
/// MUST ONLY be invoked off the CoreAudio realtime thread (`audioProcessingQueue` / `fileWriteQueue`).
private func convertPCMBuffer(
    _ input: AVAudioPCMBuffer,
    using converter: AVAudioConverter,
    targetFormat: AVAudioFormat
) -> AVAudioPCMBuffer? {
    let sampleRateRatio = targetFormat.sampleRate / max(input.format.sampleRate, 1.0)
    let outCapacity = AVAudioFrameCount(ceil(Double(input.frameLength) * sampleRateRatio)) + 16
    guard outCapacity > 0,
          let outBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCapacity) else {
        return nil
    }

    var error: NSError?
    let suppliedLock = OSAllocatedUnfairLock<Bool>(initialState: false)
    let ownedInput = OwnedPCMBuffer(input)
    let status = converter.convert(to: outBuffer, error: &error) { _, outStatus in
        let alreadySupplied = suppliedLock.withLock { state -> Bool in
            if state { return true }
            state = true
            return false
        }
        if alreadySupplied {
            outStatus.pointee = .noDataNow
            return nil
        }
        outStatus.pointee = .haveData
        return ownedInput.buffer
    }
    if status == .error || error != nil || outBuffer.frameLength == 0 {
        return nil
    }
    return outBuffer
}

/// Non-isolated concurrency helper ensuring CoreAudio realtime tap closures and `SFSpeechRecognizer`
/// completion callbacks NEVER inherit `@MainActor` runtime assertions under Swift 6 SE-0423.
private enum SpeechConcurrencyBridge {
    nonisolated static func installTapNonisolated(
        on inputNode: AVAudioInputNode,
        format: AVAudioFormat?,
        bufferSize: AVAudioFrameCount,
        handler: @escaping @Sendable (AVAudioPCMBuffer, AVAudioTime) -> Void
    ) {
        inputNode.installTap(onBus: 0, bufferSize: bufferSize, format: format) { buffer, time in
            handler(buffer, time)
        }
    }

    nonisolated static func startRecognitionTaskNonisolated(
        recognizer: SFSpeechRecognizer,
        request: SFSpeechAudioBufferRecognitionRequest,
        handler: @escaping @Sendable (String?, Bool, Error?) -> Void
    ) -> SFSpeechRecognitionTask {
        recognizer.recognitionTask(with: request) { result, error in
            let text = result?.bestTranscription.formattedString
            let isFinal = result?.isFinal ?? false
            handler(text, isFinal, error)
        }
    }
}

#if compiler(>=6.2)
/// iOS 26+ `SpeechAnalyzer` + `DictationTranscriber(.progressiveLongDictation)` session driver.
/// All mutable state including `readerTask` is strictly synchronized under `lock` (`MW-012`).
@available(iOS 26.0, *)
private final class IOS26SpeechAnalyzerDriver: @unchecked Sendable {
    private let analyzer: SpeechAnalyzer
    private let transcriber: DictationTranscriber
    let targetFormat: AVAudioFormat
    private let continuation: AsyncStream<AnalyzerInput>.Continuation
    private let lock = OSAllocatedUnfairLock<State>(initialState: State())

    private struct State: Sendable {
        var committedSegments: [String] = []
        var volatileTail: String = ""
        var finished = false
        var readerTask: Task<Void, Never>?
    }

    static func makeIfReady(
        locale: Locale,
        contextualStrings: [String],
        onUpdate: @escaping @Sendable (String, String, Int) -> Void
    ) async -> IOS26SpeechAnalyzerDriver? {
        guard let supported = await DictationTranscriber.supportedLocale(equivalentTo: locale) else {
            return nil
        }
        let transcriber = DictationTranscriber(
            locale: supported,
            preset: .progressiveLongDictation
        )
        let status = await AssetInventory.status(forModules: [transcriber])
        guard status == .installed else {
            Task.detached(priority: .utility) {
                let dlTranscriber = DictationTranscriber(
                    locale: supported,
                    preset: .progressiveLongDictation
                )
                if let downloader = try? await AssetInventory.assetInstallationRequest(supporting: [dlTranscriber]) {
                    try? await downloader.downloadAndInstall()
                }
            }
            return nil
        }

        guard let bestFormat = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
            return nil
        }

        let options = SpeechAnalyzer.Options(priority: .userInitiated, modelRetention: .whileInUse)
        let analyzer = SpeechAnalyzer(modules: [transcriber], options: options)
        if !contextualStrings.isEmpty {
            let ctx = AnalysisContext()
            ctx.contextualStrings[.general] = Array(contextualStrings.prefix(100))
            try? await analyzer.setContext(ctx)
        }

        let (stream, continuation) = AsyncStream<AnalyzerInput>.makeStream(bufferingPolicy: .bufferingNewest(32))
        let driver = IOS26SpeechAnalyzerDriver(
            analyzer: analyzer,
            transcriber: transcriber,
            targetFormat: bestFormat,
            continuation: continuation
        )
        do {
            try await analyzer.start(inputSequence: stream)
        } catch {
            continuation.finish()
            return nil
        }
        driver.startResultLoop(onUpdate: onUpdate)
        return driver
    }

    private init(
        analyzer: SpeechAnalyzer,
        transcriber: DictationTranscriber,
        targetFormat: AVAudioFormat,
        continuation: AsyncStream<AnalyzerInput>.Continuation
    ) {
        self.analyzer = analyzer
        self.transcriber = transcriber
        self.targetFormat = targetFormat
        self.continuation = continuation
    }

    private struct UncheckedSpeechBox<T>: @unchecked Sendable {
        let value: T
    }

    private func startResultLoop(onUpdate: @escaping @Sendable (String, String, Int) -> Void) {
        let transcriberBox = UncheckedSpeechBox(value: self.transcriber)
        let task = Task.detached(priority: .userInitiated) { [weak self] in
            do {
                for try await result in transcriberBox.value.results {
                    guard let self else { break }
                    let piece = String(result.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                    let snapshot: (String, String, Int) = self.lock.withLock { st in
                        if result.isFinal {
                            if !piece.isEmpty {
                                st.committedSegments.append(piece)
                            }
                            st.volatileTail = ""
                        } else {
                            st.volatileTail = piece
                        }
                        let joined = (st.committedSegments + (st.volatileTail.isEmpty ? [] : [st.volatileTail]))
                            .joined()
                        return (joined, st.volatileTail, st.committedSegments.count)
                    }
                    onUpdate(snapshot.0, snapshot.1, snapshot.2)
                }
            } catch {
                // Handled gracefully during finalize/cancel
            }
        }
        let shouldCancelImmediately: Bool = lock.withLock { st in
            if st.finished {
                return true
            }
            st.readerTask = task
            return false
        }
        if shouldCancelImmediately {
            task.cancel()
        }
    }

    func yieldBuffer(_ owned: OwnedPCMBuffer) {
        let isFinished = lock.withLock { $0.finished }
        guard !isFinished else { return }
        continuation.yield(AnalyzerInput(buffer: owned.buffer))
    }

    func finalizeAndCollect(timeoutMs: UInt64 = 650) async -> (transcript: String, segmentCount: Int) {
        let alreadyFinished = lock.withLock { st -> Bool in
            let prev = st.finished
            st.finished = true
            return prev
        }
        if !alreadyFinished {
            // CRITICAL (AnySpeechRecognizer fix): ALWAYS finish continuation BEFORE finalize!
            continuation.finish()
            let analyzerBox = UncheckedSpeechBox(value: analyzer)
            try? await withThrowingTaskGroup(of: Void.self) { group in
                group.addTask {
                    try await analyzerBox.value.finalizeAndFinishThroughEndOfInput()
                }
                group.addTask {
                    try await Task.sleep(nanoseconds: timeoutMs * 1_000_000)
                }
                _ = try? await group.next()
                group.cancelAll()
            }
        }
        let taskToCancel = lock.withLock { st -> Task<Void, Never>? in
            let existing = st.readerTask
            st.readerTask = nil
            return existing
        }
        taskToCancel?.cancel()

        return lock.withLock { st in
            let combined = (st.committedSegments + (st.volatileTail.isEmpty ? [] : [st.volatileTail])).joined()
            return (combined, max(1, st.committedSegments.count))
        }
    }

    func cancel() {
        let taskToCancel = lock.withLock { st -> Task<Void, Never>? in
            st.finished = true
            let existing = st.readerTask
            st.readerTask = nil
            return existing
        }
        continuation.finish()
        taskToCancel?.cancel()
        let analyzerBox = UncheckedSpeechBox(value: analyzer)
        Task.detached {
            await analyzerBox.value.cancelAndFinishNow()
        }
    }
}
#endif

/// Low-latency, Swift 6 strict-concurrency-clean native iOS Chinese speech & dual-tee audio engine.
///
/// Concurrency & realtime safety guarantees (`MW-012` / `MW-010` / `IOS-15`):
/// - **Zero heavy work on CoreAudio realtime thread**: `handleRealtimeAudioTap` ONLY computes
///   stack-only `vDSP_rmsqv` + raw PCM copy into a pre-allocated ring buffer via `withLockIfAvailable`
///   and wakes dedicated serial `audioProcessingQueue`. Zero `JSONSerialization`, zero Swift
///   `Dictionary`, zero `AVAudioConverter`, zero `DispatchQueue.main`/`Task` inside the audio tap!
/// - **Zero cross-thread ARC races**:
///   - `targetsLock` atomically protects all tap-consumed ASR references (`recognitionRequest`,
///     `speechConverter`, `speechTargetFormat`, `ios26DriverBox`).
///   - `fileWriteQueue` exclusively owns `audioFile`, `fileConverter`, `fileProcessingFormat`.
///   - `controlQueue` exclusively owns `audioEngine`, `recognizer`, `recognitionTask`, and timers.
/// - **Monotonic `recognitionGeneration` guard**: prevents stale callbacks from prior 48s rollover
///   tasks from duplicating transcripts.
/// - **Pre-start cancellation tracking**: prevents hot-mic capture if user cancels while permission
///   prompts are presented.
@MainActor
final class NativeSpeechEngine {
    typealias EventEmitter = @MainActor (String) -> Void

    private let emitJSON: EventEmitter
    private let pipeline: SpeechAudioPipeline
    private var cancelledBeforeStart: Set<String> = []
    private var cancelAllEpoch: UInt64 = 0

    init(emitJSON: @escaping EventEmitter) {
        self.emitJSON = emitJSON
        self.pipeline = SpeechAudioPipeline { payload in
            Task { @MainActor in
                emitJSON(payload)
            }
        }
    }

    func handleBridgeMessage(_ body: Any) {
        guard let dict = body as? [String: Any],
              let action = (dict["action"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() else {
            return
        }

        switch action {
        case "checkpermissions":
            let reqId = (dict["reqId"] as? String) ?? ""
            checkPermissions(reqId: reqId)
        case "warm":
            let options = dict
            let locale = (options["locale"] as? String) ?? "zh-CN"
            let hints = (options["contextualStrings"] as? [String]) ?? []
            let useOnDeviceSpeech = (options["liveSpeechRecognition"] as? Bool) ?? false
            pipeline.warm(
                localeIdentifier: locale,
                contextualStrings: hints,
                useOnDeviceSpeech: useOnDeviceSpeech
            )
        case "start":
            let options = dict
            let sessionId = (options["sessionId"] as? String) ?? UUID().uuidString
            cancelledBeforeStart.remove(sessionId)
            let startEpoch = cancelAllEpoch
            let modeRaw = (options["mode"] as? String)?.lowercased() ?? "capture"
            let mode = NativeSpeechMode(rawValue: modeRaw) ?? .capture
            let locale = (options["locale"] as? String) ?? "zh-CN"
            let hints = (options["contextualStrings"] as? [String]) ?? []
            let defaultRecord = true
            let recordAudio = (options["recordAudio"] as? Bool) ?? (options["saveAudio"] as? Bool) ?? defaultRecord
            let maxDurationSec = (options["maxDurationSec"] as? NSNumber)?.doubleValue ?? 120.0
            let preferOnDevice = (options["preferOnDevice"] as? Bool) ?? true
            let useOnDeviceSpeech = (options["liveSpeechRecognition"] as? Bool) ?? false
            let cfg = NativeSpeechStartConfig(
                sessionId: sessionId,
                mode: mode,
                localeIdentifier: locale,
                contextualStrings: Array(hints.prefix(100)),
                recordAudio: recordAudio,
                maxDurationSec: max(5.0, min(180.0, maxDurationSec)),
                preferOnDevice: preferOnDevice,
                useOnDeviceSpeech: useOnDeviceSpeech
            )
            Task { @MainActor [weak self] in
                await self?.startWithPermissions(cfg, startEpoch: startEpoch)
            }
        case "stop":
            let sessionId = dict["sessionId"] as? String
            if let sessionId, !sessionId.isEmpty {
                if !pipeline.isSessionActive(sessionId) {
                    recordCancelledBeforeStart(sessionId)
                }
            } else if !pipeline.isActive {
                cancelAllEpoch &+= 1
            }
            Task { @MainActor [weak self] in
                await self?.pipeline.stop(sessionId: sessionId)
            }
        case "cancel":
            let sessionId = dict["sessionId"] as? String
            if let sessionId, !sessionId.isEmpty {
                recordCancelledBeforeStart(sessionId)
            } else {
                cancelAllEpoch &+= 1
            }
            pipeline.cancel(sessionId: sessionId)
        case "acknowledgedraftuploaded", "deletedraft", "delete":
            if let sessionId = (dict["sessionId"] as? String) ?? (dict["draftId"] as? String) {
                NativeAudioStore.shared.acknowledgeUploaded(sessionId: sessionId)
            }
        case "purgeall":
            let reqId = (dict["reqId"] as? String) ?? ""
            cancelAllEpoch &+= 1
            pipeline.cancel(sessionId: nil)
            let deletedCount = NativeAudioStore.shared.purgeAllLocalAudio()
            var payload: [String: Any] = [
                "type": "speech.purged",
                "ok": true,
                "deletedCount": deletedCount,
            ]
            if !reqId.isEmpty {
                payload["reqId"] = reqId
            }
            emitDict(payload)
        default:
            if let reqId = dict["reqId"] as? String, !reqId.isEmpty {
                emitDict([
                    "type": "speech.error",
                    "reqId": reqId,
                    "ok": false,
                    "code": "unsupported_action",
                    "message": "不支持的语音控制指令",
                ])
            }
        }
    }

    func cancel(sessionId: String?) {
        if let sessionId, !sessionId.isEmpty {
            recordCancelledBeforeStart(sessionId)
        } else {
            cancelAllEpoch &+= 1
        }
        pipeline.cancel(sessionId: sessionId)
    }

    func shutdown() {
        cancelAllEpoch &+= 1
        pipeline.shutdown()
    }

    var isActivelyRecording: Bool {
        pipeline.isActive
    }

    private func recordCancelledBeforeStart(_ sessionId: String) {
        if cancelledBeforeStart.count >= 64 {
            cancelledBeforeStart.removeAll()
        }
        cancelledBeforeStart.insert(sessionId)
    }

    // MARK: - Permissions

    private func checkPermissions(reqId: String = "") {
        let micStatus = Self.currentMicStatusString()
        let speechStatus = Self.currentSpeechStatusString()
        let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN"))
        let onDevice = recognizer?.supportsOnDeviceRecognition ?? false
        let granted = (micStatus == "granted") && (speechStatus == "granted")
        var payload: [String: Any] = [
            "type": "speech.permission",
            "ok": true,
            "granted": granted,
            "micGranted": (micStatus == "granted"),
            "mic": micStatus,
            "speech": speechStatus,
            "onDeviceAvailable": onDevice,
            "engine": "ios_sf_speech",
        ]
        if !reqId.isEmpty {
            payload["reqId"] = reqId
        }
        emitDict(payload)
    }

    private func startWithPermissions(_ config: NativeSpeechStartConfig, startEpoch: UInt64) async {
        // 1. Microphone permission (`requestRecordPermission`)
        let micGranted = await Self.ensureMicPermission()
        if cancelAllEpoch != startEpoch || cancelledBeforeStart.remove(config.sessionId) != nil {
            return
        }
        guard micGranted else {
            emitDict([
                "type": "speech.error",
                "sessionId": config.sessionId,
                "mode": config.mode.rawValue,
                "code": "mic_denied",
                "message": "麦克风权限未开启，可在系统设置里打开，现在先打字记下吧",
                "partialTranscript": "",
            ])
            return
        }

        // 2. Speech recognition permission ONLY when caller explicitly opts into `liveSpeechRecognition: true` (`Part II #2`).
        // Default (`useOnDeviceSpeech == false`) skips `SFSpeechRecognizer.requestAuthorization` completely so users never hit
        // the blocking English Speech Recognition TCC popup or lose 21s of opening audio.
        var speechGranted = false
        if config.useOnDeviceSpeech {
            speechGranted = await Self.ensureSpeechPermission()
            if cancelAllEpoch != startEpoch || cancelledBeforeStart.remove(config.sessionId) != nil {
                return
            }
            if !speechGranted && !config.recordAudio {
                emitDict([
                    "type": "speech.error",
                    "sessionId": config.sessionId,
                    "mode": config.mode.rawValue,
                    "code": "speech_denied",
                    "message": "语音识别未开启，先打字记下吧",
                    "partialTranscript": "",
                ])
                return
            }
        }

        await pipeline.start(config: config, speechAuthorized: config.useOnDeviceSpeech && speechGranted)
    }

    private static func currentMicStatusString() -> String {
        if #available(iOS 17.0, *) {
            switch AVAudioApplication.shared.recordPermission {
            case .granted: return "granted"
            case .denied: return "denied"
            case .undetermined: return "undetermined"
            @unknown default: return "undetermined"
            }
        } else {
            switch AVAudioSession.sharedInstance().recordPermission {
            case .granted: return "granted"
            case .denied: return "denied"
            case .undetermined: return "undetermined"
            @unknown default: return "undetermined"
            }
        }
    }

    private static func currentSpeechStatusString() -> String {
        switch SFSpeechRecognizer.authorizationStatus() {
        case .authorized: return "granted"
        case .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "undetermined"
        @unknown default: return "undetermined"
        }
    }

    nonisolated private static func ensureMicPermission() async -> Bool {
        if #available(iOS 17.0, *) {
            switch AVAudioApplication.shared.recordPermission {
            case .granted: return true
            case .denied: return false
            case .undetermined:
                return await AVAudioApplication.requestRecordPermission()
            @unknown default: return false
            }
        } else {
            switch AVAudioSession.sharedInstance().recordPermission {
            case .granted: return true
            case .denied: return false
            case .undetermined:
                return await withCheckedContinuation { cont in
                    AVAudioSession.sharedInstance().requestRecordPermission { ok in
                        cont.resume(returning: ok)
                    }
                }
            @unknown default: return false
            }
        }
    }

    nonisolated private static func ensureSpeechPermission() async -> Bool {
        switch SFSpeechRecognizer.authorizationStatus() {
        case .authorized: return true
        case .denied, .restricted: return false
        case .notDetermined:
            return await withCheckedContinuation { cont in
                SFSpeechRecognizer.requestAuthorization { status in
                    cont.resume(returning: status == .authorized)
                }
            }
        @unknown default: return false
        }
    }

    private func emitDict(_ dict: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
              let json = String(data: data, encoding: .utf8) else {
            return
        }
        emitJSON(json)
    }
}

// MARK: - Non-Isolated Race-Free Dual-Tee Audio & Speech Pipeline (`MW-012`)

private final class SpeechAudioPipeline: @unchecked Sendable {
    private let emitRawJSON: @Sendable (String) -> Void
    private let controlQueue = DispatchQueue(label: "app.mindweave.speech.control", qos: .userInitiated)
    private let audioProcessingQueue = DispatchQueue(label: "app.mindweave.speech.process", qos: .userInitiated)
    private let fileWriteQueue = DispatchQueue(label: "app.mindweave.speech.filewrite", qos: .utility)

    private struct RuntimeState: Sendable {
        var activeSessionId: String?
        var activeMode: NativeSpeechMode = .capture
        var bootRequestUptime: TimeInterval = 0
        var startUptime: TimeInterval = 0
        var lastRmsEmitUptime: TimeInterval = 0
        var committedSegments: [String] = []
        var currentSegmentText: String = ""
        var segmentCount: Int = 1
        var recognitionGeneration: UInt64 = 0
        var engineName: String = "ios_audio_only"
        var onDevice: Bool = false
        var contextualStrings: [String] = []
        var localeIdentifier: String = "zh-CN"
        var preferOnDevice: Bool = true
        var retriedCloudFallback: Bool = false
        var recordingFileURL: URL?
        var recordAudio: Bool = true
        var engineStarted: Bool = false
        var speechReadyEmitted: Bool = false
        var isStopping: Bool = false
    }

    /// Lock-protected atomic snapshot of ASR targets consumed on `audioProcessingQueue`
    /// and swapped on `controlQueue` — eliminates all cross-thread ARC races (`MW-012`).
    private struct TapTargets: @unchecked Sendable {
        var sessionId: String?
        var recordAudio: Bool = false
        var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
        var speechConverter: AVAudioConverter?
        var speechTargetFormat: AVAudioFormat?
        #if compiler(>=6.2)
        var ios26DriverBox: AnyObject?
        #endif
    }

    private struct MailboxItem: Sendable {
        let buffer: OwnedPCMBuffer
        let rms: Double
        let uptime: TimeInterval
        let sessionId: String
        let mode: String
    }

    private struct MailboxState: Sendable {
        var acceptingSessionId: String?
        var ring = FixedRingBuffer<MailboxItem>(capacity: 24)
        var drainScheduled: Bool = false
    }

    private let stateLock = OSAllocatedUnfairLock<RuntimeState>(initialState: RuntimeState())
    private let targetsLock = OSAllocatedUnfairLock<TapTargets>(initialState: TapTargets())
    private let mailboxLock = OSAllocatedUnfairLock<MailboxState>(initialState: MailboxState())

    // Exclusively owned by `controlQueue`
    private var audioEngine = AVAudioEngine()
    private var recognizer: SFSpeechRecognizer?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var readyFallbackTimer: DispatchSourceTimer?
    private var rolloverTimer: DispatchSourceTimer?
    private var maxDurationTimer: DispatchSourceTimer?
    private var keepAliveTimer: DispatchSourceTimer?
    private var observers: [NSObjectProtocol] = []

    // Exclusively owned by `fileWriteQueue` (ZERO cross-queue access!)
    private var fileWriterSessionId: String?
    private var audioFile: AVAudioFile?
    private var fileConverter: AVAudioConverter?
    private var fileProcessingFormat: AVAudioFormat?

    private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "SpeechEngine")

    var isActive: Bool {
        stateLock.withLock { $0.activeSessionId != nil }
    }

    func isSessionActive(_ sessionId: String) -> Bool {
        stateLock.withLock { $0.activeSessionId == sessionId }
    }

    init(emitRawJSON: @escaping @Sendable (String) -> Void) {
        self.emitRawJSON = emitRawJSON
        installAudioSessionObservers()
    }

    deinit {
        for token in observers {
            NotificationCenter.default.removeObserver(token)
        }
    }

    func warm(
        localeIdentifier: String,
        contextualStrings: [String],
        useOnDeviceSpeech: Bool = false
    ) {
        controlQueue.async { [weak self] in
            guard let self else { return }
            self.stateLock.withLock { st in
                st.localeIdentifier = localeIdentifier
                st.contextualStrings = Array(contextualStrings.prefix(100))
            }
            if useOnDeviceSpeech {
                if self.recognizer == nil || self.recognizer?.locale.identifier != localeIdentifier {
                    self.recognizer = SFSpeechRecognizer(locale: Locale(identifier: localeIdentifier))
                }
            }
            // Do NOT mutate global AVAudioSession category during warm() so Bluetooth A2DP playback stays intact.
            self.audioEngine.prepare()
        }
    }

    #if compiler(>=6.2)
    private struct IOS26DriverHandoff: @unchecked Sendable {
        let driver: AnyObject
        let format: AVAudioFormat
    }

    private struct SendableAnyObjectBox: @unchecked Sendable {
        let value: AnyObject
    }
    #endif

    private struct SendableFormatBox: @unchecked Sendable {
        let format: AVAudioFormat
    }

    private struct SendableBox<T>: @unchecked Sendable {
        let value: T
    }

    func start(config: NativeSpeechStartConfig, speechAuthorized: Bool) async {
        // B4 mode exclusivity: cancel any overlapping session first.
        cancel(sessionId: nil)

        let startedAt = ProcessInfo.processInfo.systemUptime
        let allowLiveSpeech = config.useOnDeviceSpeech && speechAuthorized

        // Opportunistically probe iOS 26 SpeechAnalyzer ONLY when caller explicitly opted into liveSpeechRecognition (`Part II #2`).
        #if compiler(>=6.2)
        let readyHandoff: IOS26DriverHandoff?
        if allowLiveSpeech, #available(iOS 26.0, *) {
            let sid = config.sessionId
            let modeStr = config.mode.rawValue
            if let drv = await IOS26SpeechAnalyzerDriver.makeIfReady(
                locale: Locale(identifier: config.localeIdentifier),
                contextualStrings: config.contextualStrings,
                onUpdate: { [weak self] fullText, volatileTail, segCount in
                    self?.handleIOS26Partial(
                        sessionId: sid,
                        mode: modeStr,
                        transcript: fullText,
                        volatileTail: volatileTail,
                        segmentIndex: segCount
                    )
                }
            ) {
                readyHandoff = IOS26DriverHandoff(driver: drv, format: drv.targetFormat)
            } else {
                readyHandoff = nil
            }
        } else {
            readyHandoff = nil
        }
        #endif

        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            controlQueue.async { [weak self] in
                defer { cont.resume() }
                guard let self else { return }

                self.readyFallbackTimer?.cancel()
                self.readyFallbackTimer = nil
                self.keepAliveTimer?.cancel()
                self.keepAliveTimer = nil
                NativeAudioSession.setSpeechEngineHoldingSession(true)

                guard self.configureAudioSessionIfNeeded(activate: true) else {
                    NativeAudioSession.setSpeechEngineHoldingSession(false)
                    self.emitDict([
                        "type": "speech.error",
                        "sessionId": config.sessionId,
                        "mode": config.mode.rawValue,
                        "code": "audio_session_failed",
                        "message": "音频通道暂时不可用，请重试",
                        "partialTranscript": "",
                    ])
                    return
                }

                let inputNode = self.audioEngine.inputNode
                inputNode.removeTap(onBus: 0)
                let hwFormat = inputNode.outputFormat(forBus: 0)
                guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0 else {
                    NativeAudioSession.setSpeechEngineHoldingSession(false)
                    self.emitDict([
                        "type": "speech.error",
                        "sessionId": config.sessionId,
                        "mode": config.mode.rawValue,
                        "code": "audio_format_invalid",
                        "message": "麦克风尚未就绪，请稍后再试",
                        "partialTranscript": "",
                    ])
                    return
                }

                let hwFormatBox = SendableFormatBox(format: hwFormat)
                let recordingURL: URL? = self.fileWriteQueue.sync {
                    self.closeAudioFileOnFileQueue()
                    guard config.recordAudio else { return nil }
                    let outURL = NativeAudioStore.shared.makeRecordingURL(sessionId: config.sessionId)
                    try? FileManager.default.removeItem(at: outURL)
                    return self.openAudioFileOnFileQueue(
                        sessionId: config.sessionId,
                        outURL: outURL,
                        hwFormat: hwFormatBox.format
                    ) ? outURL : nil
                }

                var engineName = allowLiveSpeech ? "ios_sf_speech" : "ios_audio_only"
                var usingOnDevice = false
                var initialTargets = TapTargets()
                initialTargets.sessionId = config.sessionId
                initialTargets.recordAudio = (recordingURL != nil)

                #if compiler(>=6.2)
                if allowLiveSpeech, let handoff = readyHandoff {
                    initialTargets.ios26DriverBox = handoff.driver
                    initialTargets.speechTargetFormat = handoff.format
                    if handoff.format != hwFormat {
                        initialTargets.speechConverter = AVAudioConverter(from: hwFormat, to: handoff.format)
                    }
                    engineName = "ios_speech_analyzer"
                    usingOnDevice = true
                }
                #endif

                let initialEngineName = engineName
                let initialUsingOnDevice = usingOnDevice
                let finalRecordingURL = recordingURL
                let frozenTargets = initialTargets

                self.stateLock.withLock { st in
                    st.activeSessionId = config.sessionId
                    st.activeMode = config.mode
                    st.bootRequestUptime = startedAt
                    st.startUptime = startedAt
                    st.lastRmsEmitUptime = 0
                    st.committedSegments = []
                    st.currentSegmentText = ""
                    st.segmentCount = 1
                    st.recognitionGeneration &+= 1
                    st.engineName = initialEngineName
                    st.onDevice = initialUsingOnDevice
                    st.contextualStrings = config.contextualStrings
                    st.localeIdentifier = config.localeIdentifier
                    st.preferOnDevice = config.preferOnDevice
                    st.retriedCloudFallback = false
                    st.recordingFileURL = finalRecordingURL
                    st.recordAudio = (finalRecordingURL != nil)
                    st.engineStarted = false
                    st.speechReadyEmitted = false
                    st.isStopping = false
                }

                self.targetsLock.withLock { $0 = frozenTargets }
                self.mailboxLock.withLock { box in
                    box.ring.removeAll()
                    box.acceptingSessionId = config.sessionId
                }

                if allowLiveSpeech && engineName == "ios_sf_speech" {
                    let startedOnDevice = self.startLegacySFSpeechSegment(
                        sessionId: config.sessionId,
                        mode: config.mode,
                        localeIdentifier: config.localeIdentifier,
                        contextualStrings: config.contextualStrings,
                        preferOnDevice: config.preferOnDevice
                    )
                    usingOnDevice = startedOnDevice
                    self.stateLock.withLock { $0.onDevice = startedOnDevice }
                    self.scheduleRolloverTimer(sessionId: config.sessionId)
                }

                let capturedSessionId = config.sessionId
                let capturedMode = config.mode.rawValue
                SpeechConcurrencyBridge.installTapNonisolated(
                    on: inputNode,
                    format: hwFormat,
                    bufferSize: 1024
                ) { [weak self] buffer, _ in
                    self?.handleRealtimeAudioTap(
                        buffer: buffer,
                        sessionId: capturedSessionId,
                        mode: capturedMode
                    )
                }

                do {
                    self.audioEngine.prepare()
                    try self.audioEngine.start()
                } catch {
                    inputNode.removeTap(onBus: 0)
                    self.mailboxLock.withLock { box in
                        box.acceptingSessionId = nil
                        box.ring.removeAll()
                    }
                    self.teardownLegacySpeechOnly()
                    self.clearTapTargets()
                    self.fileWriteQueue.sync {
                        self.closeAudioFileOnFileQueue()
                    }
                    if let url = recordingURL {
                        NativeAudioStore.shared.discard(sessionId: config.sessionId)
                        try? FileManager.default.removeItem(at: url)
                    }
                    self.stateLock.withLock { st in
                        st.activeSessionId = nil
                        st.recordingFileURL = nil
                        st.engineStarted = false
                        st.speechReadyEmitted = false
                    }
                    NativeAudioSession.setSpeechEngineHoldingSession(false)
                    self.emitDict([
                        "type": "speech.error",
                        "sessionId": config.sessionId,
                        "mode": config.mode.rawValue,
                        "code": "engine_start_failed",
                        "message": "无法启动麦克风，请重试",
                        "partialTranscript": "",
                    ])
                    return
                }

                self.stateLock.withLock { st in
                    if st.activeSessionId == config.sessionId {
                        st.engineStarted = true
                    }
                }

                self.scheduleMaxDurationTimer(
                    sessionId: config.sessionId,
                    maxDurationSec: config.maxDurationSec
                )

                // Emit `speech.ready` ONLY AFTER `audioEngine.start()` succeeds and the audio tap is actively writing
                // frames (`processBufferedAudioItem`), with a 250ms post-start safety timer so silent/mock input units
                // still settle deterministically (`Part II #2`).
                self.scheduleReadyFallbackTimer(sessionId: config.sessionId)
            }
        }
    }

    private func scheduleReadyFallbackTimer(sessionId: String) {
        readyFallbackTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: controlQueue)
        timer.schedule(deadline: .now() + 0.25)
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            self.readyFallbackTimer?.cancel()
            self.readyFallbackTimer = nil
            self.emitSpeechReadyIfNeeded(
                sessionId: sessionId,
                triggerUptime: ProcessInfo.processInfo.systemUptime
            )
        }
        readyFallbackTimer = timer
        timer.resume()
    }

    private func emitSpeechReadyIfNeeded(sessionId: String, triggerUptime: TimeInterval) {
        let readySnapshot: (String, String, Bool, Int)? = stateLock.withLock { st in
            guard st.activeSessionId == sessionId,
                  st.engineStarted,
                  !st.isStopping,
                  !st.speechReadyEmitted else {
                return nil
            }
            st.speechReadyEmitted = true
            st.startUptime = triggerUptime
            let latencyMs = max(0, Int((triggerUptime - st.bootRequestUptime) * 1000.0))
            return (st.activeMode.rawValue, st.engineName, st.onDevice, latencyMs)
        }
        guard let readySnapshot else { return }
        controlQueue.async { [weak self] in
            self?.readyFallbackTimer?.cancel()
            self?.readyFallbackTimer = nil
        }
        emitDict([
            "type": "speech.ready",
            "sessionId": sessionId,
            "mode": readySnapshot.0,
            "engine": readySnapshot.1,
            "onDevice": readySnapshot.2,
            "startLatencyMs": readySnapshot.3,
        ])
    }

    func stop(sessionId: String?) async {
        let stopDecision: (Bool, Bool) = stateLock.withLock { st in
            guard let active = st.activeSessionId, !st.isStopping else { return (false, false) }
            if let sessionId, !sessionId.isEmpty, sessionId != active { return (false, false) }
            st.isStopping = true
            return (true, st.engineName != "ios_audio_only")
        }
        guard stopDecision.0 else { return }
        let wasUsingLiveSpeech = stopDecision.1

        // Allow trailing ~90ms CoreAudio buffer to flush before removing tap so final spoken syllable is preserved.
        try? await Task.sleep(nanoseconds: 90_000_000)

        // 1. Stop timers and CoreAudio tap first so no new frames enter the ring buffer.
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            controlQueue.async { [weak self] in
                defer { cont.resume() }
                guard let self else { return }
                self.readyFallbackTimer?.cancel()
                self.readyFallbackTimer = nil
                self.rolloverTimer?.cancel()
                self.rolloverTimer = nil
                self.maxDurationTimer?.cancel()
                self.maxDurationTimer = nil

                self.mailboxLock.withLock { box in
                    box.acceptingSessionId = nil
                }
                self.audioEngine.inputNode.removeTap(onBus: 0)
                self.audioEngine.stop()
            }
        }

        // 2. Drain remaining queued PCM frames to ASR & `.m4a` writer BEFORE clearing tap targets!
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            audioProcessingQueue.async { [weak self] in
                self?.drainRealtimeBuffers()
                cont.resume()
            }
        }

        // 3. Detach tap targets & signal endAudio() on controlQueue.
        #if compiler(>=6.2)
        let activeIOS26Box: SendableAnyObjectBox? = await withCheckedContinuation { cont in
            controlQueue.async { [weak self] in
                guard let self else {
                    cont.resume(returning: nil)
                    return
                }
                let oldTargets = self.clearTapTargets()
                oldTargets.recognitionRequest?.endAudio()
                let box = oldTargets.ios26DriverBox.map(SendableAnyObjectBox.init)
                cont.resume(returning: box)
            }
        }
        #else
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            controlQueue.async { [weak self] in
                defer { cont.resume() }
                guard let self else { return }
                let oldTargets = self.clearTapTargets()
                oldTargets.recognitionRequest?.endAudio()
            }
        }
        #endif

        // Wait briefly for trailing Chinese syllables ONLY when live on-device ASR was enabled.
        let finalIOS26Result: (String, Int)?
        #if compiler(>=6.2)
        if wasUsingLiveSpeech, #available(iOS 26.0, *), let drv = activeIOS26Box?.value as? IOS26SpeechAnalyzerDriver {
            finalIOS26Result = await drv.finalizeAndCollect(timeoutMs: 650)
        } else {
            if wasUsingLiveSpeech {
                try? await Task.sleep(nanoseconds: 280_000_000)
            }
            finalIOS26Result = nil
        }
        #else
        if wasUsingLiveSpeech {
            try? await Task.sleep(nanoseconds: 280_000_000)
        }
        finalIOS26Result = nil
        #endif

        // Drain serial file writer queue so `.m4a` MOOV atom flushes cleanly before reading!
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            fileWriteQueue.async { [weak self] in
                self?.closeAudioFileOnFileQueue()
                cont.resume()
            }
        }

        // Collect final snapshot & emit speech.final
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            controlQueue.async { [weak self] in
                defer { cont.resume() }
                guard let self else { return }
                self.teardownLegacySpeechOnly()

                let snapshot = self.stateLock.withLock { st -> (String, NativeSpeechMode, String, Int, String, Bool, URL?, TimeInterval) in
                    let sid = st.activeSessionId ?? (sessionId ?? "")
                    let mode = st.activeMode
                    let finalText: String
                    let segCount: Int
                    if let finalIOS26Result {
                        finalText = finalIOS26Result.0.trimmingCharacters(in: .whitespacesAndNewlines)
                        segCount = finalIOS26Result.1
                    } else {
                        var parts = st.committedSegments
                        if !st.currentSegmentText.isEmpty {
                            parts.append(st.currentSegmentText)
                        }
                        finalText = parts.joined().trimmingCharacters(in: .whitespacesAndNewlines)
                        segCount = max(1, st.segmentCount)
                    }
                    let engineName = st.engineName
                    let onDevice = st.onDevice
                    let recURL = st.recordingFileURL
                    let duration = max(0.0, ProcessInfo.processInfo.systemUptime - st.startUptime)
                    st.activeSessionId = nil
                    st.engineStarted = false
                    st.speechReadyEmitted = false
                    st.isStopping = false
                    st.recordingFileURL = nil
                    return (sid, mode, finalText, segCount, engineName, onDevice, recURL, duration)
                }

                var audioUrl = ""
                var byteLength = 0
                if let recURL = snapshot.6,
                   let attrs = try? FileManager.default.attributesOfItem(atPath: recURL.path),
                   let size = attrs[.size] as? Int,
                   size > 0 {
                    byteLength = size
                    audioUrl = NativeAudioStore.shared.register(
                        sessionId: snapshot.0,
                        fileURL: recURL,
                        metadata: [
                            "sessionId": snapshot.0,
                            "mode": snapshot.1.rawValue,
                            "clientTranscript": snapshot.2,
                            "speechEngine": snapshot.4,
                            "audioDurationMs": Int(snapshot.7 * 1000.0),
                        ]
                    )
                } else if let recURL = snapshot.6 {
                    try? FileManager.default.removeItem(at: recURL)
                }

                self.emitDict([
                    "type": "speech.final",
                    "sessionId": snapshot.0,
                    "mode": snapshot.1.rawValue,
                    "transcript": snapshot.2,
                    "audioUrl": audioUrl,
                    "audioToken": audioUrl.isEmpty ? "" : NativeAudioStore.shared.sessionToken,
                    "audioMimeType": audioUrl.isEmpty ? "" : "audio/mp4",
                    "audioByteLength": byteLength,
                    "durationMs": Int(snapshot.7 * 1000.0),
                    "engine": snapshot.4,
                    "onDevice": snapshot.5,
                    "segmentCount": snapshot.3,
                ])

                self.scheduleWarmKeepAliveDeactivation()
            }
        }
    }

    func cancel(sessionId: String?) {
        controlQueue.async { [weak self] in
            guard let self else { return }
            let targetURL: (String, URL?)? = self.stateLock.withLock { st in
                guard let active = st.activeSessionId else { return nil }
                if let sessionId, !sessionId.isEmpty, sessionId != active { return nil }
                let url = st.recordingFileURL
                st.activeSessionId = nil
                st.engineStarted = false
                st.speechReadyEmitted = false
                st.isStopping = false
                st.recordingFileURL = nil
                return (active, url)
            }
            guard let targetURL else { return }

            self.readyFallbackTimer?.cancel()
            self.readyFallbackTimer = nil
            self.rolloverTimer?.cancel()
            self.rolloverTimer = nil
            self.maxDurationTimer?.cancel()
            self.maxDurationTimer = nil

            self.mailboxLock.withLock { box in
                box.acceptingSessionId = nil
                box.ring.removeAll()
            }
            self.audioEngine.inputNode.removeTap(onBus: 0)
            self.audioEngine.stop()
            self.teardownLegacySpeechOnly()

            let oldTargets = self.clearTapTargets()
            #if compiler(>=6.2)
            if #available(iOS 26.0, *), let drv = oldTargets.ios26DriverBox as? IOS26SpeechAnalyzerDriver {
                drv.cancel()
            }
            #endif

            self.fileWriteQueue.async { [weak self] in
                self?.closeAudioFileOnFileQueue()
                NativeAudioStore.shared.discard(sessionId: targetURL.0)
                if let url = targetURL.1 {
                    try? FileManager.default.removeItem(at: url)
                }
            }
            self.scheduleWarmKeepAliveDeactivation()
        }
    }

    func shutdown() {
        cancel(sessionId: nil)
        controlQueue.async { [weak self] in
            guard let self else { return }
            self.readyFallbackTimer?.cancel()
            self.readyFallbackTimer = nil
            self.keepAliveTimer?.cancel()
            self.keepAliveTimer = nil
            self.clearTapTargets()
            self.audioEngine.stop()
            self.audioEngine.reset()
            self.fileWriteQueue.async { [weak self] in
                self?.closeAudioFileOnFileQueue()
            }
            NativeAudioSession.setSpeechEngineHoldingSession(false)
            NativeAudioSession.restorePlaybackAndDeactivate()
        }
    }

    // MARK: - Realtime Audio Tap (CoreAudio IO Thread — Zero JSON / Zero Conversion / Zero Unsynchronized Refs)

    private func handleRealtimeAudioTap(
        buffer: AVAudioPCMBuffer,
        sessionId: String,
        mode: String
    ) {
        // Fast non-blocking check so stopped sessions perform zero buffer copies on the realtime thread.
        let accepting: Bool = mailboxLock.withLockIfAvailable { box in
            box.acceptingSessionId == sessionId
        } ?? false
        guard accepting else { return }

        let rms = computeNormalizedRMS(buffer)
        let nowUptime = ProcessInfo.processInfo.systemUptime
        guard let cloned = clonePCMBuffer(buffer) else { return }

        let item = MailboxItem(
            buffer: OwnedPCMBuffer(cloned),
            rms: rms,
            uptime: nowUptime,
            sessionId: sessionId,
            mode: mode
        )
        let shouldScheduleDrain: Bool = mailboxLock.withLockIfAvailable { box in
            guard box.acceptingSessionId == sessionId else { return false }
            box.ring.pushDropOldest(item)
            if box.drainScheduled {
                return false
            }
            box.drainScheduled = true
            return true
        } ?? false

        if shouldScheduleDrain {
            audioProcessingQueue.async { [weak self] in
                self?.drainRealtimeBuffers()
            }
        }
    }

    /// Consumes queued PCM frames OFF the CoreAudio realtime thread on serial `audioProcessingQueue`.
    private func drainRealtimeBuffers() {
        while true {
            let nextItem: MailboxItem? = mailboxLock.withLock { box in
                if let popped = box.ring.pop() {
                    return popped
                }
                box.drainScheduled = false
                return nil
            }
            guard let item = nextItem else { return }
            processBufferedAudioItem(item)
        }
    }

    private func processBufferedAudioItem(_ item: MailboxItem) {
        let targets = targetsLock.withLock { $0 }
        guard targets.sessionId == item.sessionId else { return }

        // Signal `speech.ready` on the very first active audio tap frame once `audioEngine.start()` succeeded (`Part II #2`).
        emitSpeechReadyIfNeeded(sessionId: item.sessionId, triggerUptime: item.uptime)

        // Tee 1: Feed Speech Recognizer (off CoreAudio thread, using strong lock-captured refs!)
        #if compiler(>=6.2)
        if #available(iOS 26.0, *), let drv = targets.ios26DriverBox as? IOS26SpeechAnalyzerDriver {
            let converted: AVAudioPCMBuffer?
            if let conv = targets.speechConverter, let fmt = targets.speechTargetFormat {
                converted = convertPCMBuffer(item.buffer.buffer, using: conv, targetFormat: fmt)
            } else {
                converted = item.buffer.buffer
            }
            if let converted {
                drv.yieldBuffer(OwnedPCMBuffer(converted))
            }
        } else {
            targets.recognitionRequest?.append(item.buffer.buffer)
        }
        #else
        targets.recognitionRequest?.append(item.buffer.buffer)
        #endif

        // Tee 2: ~8Hz RMS level emission (throttled to avoid flooding WKWebView MainActor / AX IPC)
        let shouldEmitLevel: (Bool, Int) = stateLock.withLock { st in
            guard st.activeSessionId == item.sessionId, !st.isStopping else { return (false, 0) }
            if item.uptime - st.lastRmsEmitUptime >= 0.12 {
                st.lastRmsEmitUptime = item.uptime
                return (true, max(0, Int((item.uptime - st.startUptime) * 1000.0)))
            }
            return (false, 0)
        }
        if shouldEmitLevel.0 {
            emitDict([
                "type": "speech.level",
                "sessionId": item.sessionId,
                "mode": item.mode,
                "rms": item.rms,
                "audioLevel": item.rms,
                "elapsedMs": shouldEmitLevel.1,
            ])
        }

        // Tee 3: Forward owned PCM buffer to dedicated serial `fileWriteQueue` for AAC `.m4a` encoding.
        if targets.recordAudio {
            let owned = item.buffer
            let expectedSessionId = item.sessionId
            fileWriteQueue.async { [weak self] in
                self?.writePCMOnFileQueue(owned, expectedSessionId: expectedSessionId)
            }
        }
    }

    // MARK: - File Writer Helpers (Strictly Confined to `fileWriteQueue`)

    private func openAudioFileOnFileQueue(
        sessionId: String,
        outURL: URL,
        hwFormat: AVAudioFormat
    ) -> Bool {
        let aacSettings: [String: Any] = [
            AVFormatIDKey: kAudioFormatMPEG4AAC,
            AVSampleRateKey: 16_000.0,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: 32_000,
            AVEncoderAudioQualityKey: AVAudioQuality.medium.rawValue,
        ]
        guard let targetFloat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: 16_000.0,
            channels: 1,
            interleaved: false
        ),
              let conv = AVAudioConverter(from: hwFormat, to: targetFloat),
              let file = try? AVAudioFile(
                  forWriting: outURL,
                  settings: aacSettings,
                  commonFormat: .pcmFormatFloat32,
                  interleaved: false
              ) else {
            return false
        }
        // Apply Class A FileProtectionType.complete + backup exclusion immediately upon creation (`MW-010`).
        NativeAudioStore.shared.protectRecordingFile(at: outURL)
        self.fileWriterSessionId = sessionId
        self.audioFile = file
        self.fileConverter = conv
        self.fileProcessingFormat = targetFloat
        return true
    }

    private func writePCMOnFileQueue(_ owned: OwnedPCMBuffer, expectedSessionId: String) {
        guard fileWriterSessionId == expectedSessionId,
              let file = audioFile,
              let conv = fileConverter,
              let fmt = fileProcessingFormat,
              let pcm16k = convertPCMBuffer(owned.buffer, using: conv, targetFormat: fmt) else {
            return
        }
        try? file.write(from: pcm16k)
    }

    private func closeAudioFileOnFileQueue() {
        fileWriterSessionId = nil
        audioFile = nil
        fileConverter = nil
        fileProcessingFormat = nil
    }

    @discardableResult
    private func clearTapTargets() -> TapTargets {
        targetsLock.withLock { current in
            let prev = current
            current = TapTargets()
            return prev
        }
    }

    // MARK: - Legacy iOS 16–25+ SFSpeechRecognizer Segment Engine

    private func startLegacySFSpeechSegment(
        sessionId: String,
        mode: NativeSpeechMode,
        localeIdentifier: String,
        contextualStrings: [String],
        preferOnDevice: Bool
    ) -> Bool {
        if recognizer == nil || recognizer?.locale.identifier != localeIdentifier {
            recognizer = SFSpeechRecognizer(locale: Locale(identifier: localeIdentifier))
        }
        guard let recognizer, recognizer.isAvailable else { return false }

        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        req.addsPunctuation = true
        req.taskHint = .dictation
        if !contextualStrings.isEmpty {
            req.contextualStrings = contextualStrings
        }
        let useOnDevice = preferOnDevice && recognizer.supportsOnDeviceRecognition
        req.requiresOnDeviceRecognition = useOnDevice

        let generation: UInt64 = stateLock.withLock { st in
            st.recognitionGeneration &+= 1
            return st.recognitionGeneration
        }

        let reqBox = SendableBox(value: req)
        targetsLock.withLock { targets in
            targets.sessionId = sessionId
            targets.recognitionRequest = reqBox.value
        }
        let modeStr = mode.rawValue

        self.recognitionTask = SpeechConcurrencyBridge.startRecognitionTaskNonisolated(
            recognizer: recognizer,
            request: req
        ) { [weak self] text, isFinal, error in
            self?.handleLegacyRecognitionUpdate(
                sessionId: sessionId,
                generation: generation,
                mode: modeStr,
                text: text,
                isFinal: isFinal,
                error: error
            )
        }
        return useOnDevice
    }

    private func handleLegacyRecognitionUpdate(
        sessionId: String,
        generation: UInt64,
        mode: String,
        text: String?,
        isFinal: Bool,
        error: Error?
    ) {
        if let text {
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                let emitPayload: (String, String, Int)? = stateLock.withLock { st in
                    // Ignore delayed callbacks from rolled-over or cancelled recognition tasks (`IOS-15`).
                    guard st.activeSessionId == sessionId,
                          st.recognitionGeneration == generation else {
                        return nil
                    }
                    // iOS 18 silence-gap transcript reset guard: if partial shrinks sharply and
                    // is not a prefix of currentSegmentText, commit prior text before accepting new clause!
                    if st.currentSegmentText.count >= 4,
                       trimmed.count + 4 <= st.currentSegmentText.count,
                       !st.currentSegmentText.hasPrefix(trimmed) {
                        st.committedSegments.append(st.currentSegmentText)
                        st.segmentCount += 1
                    }
                    st.currentSegmentText = trimmed
                    let combined = (st.committedSegments + [st.currentSegmentText]).joined()
                    return (combined, trimmed, st.segmentCount)
                }
                if let emitPayload {
                    emitDict([
                        "type": "speech.partial",
                        "sessionId": sessionId,
                        "mode": mode,
                        "transcript": emitPayload.0,
                        "volatileTail": emitPayload.1,
                        "segmentIndex": emitPayload.2,
                    ])
                }
            }
        }

        if let nsErr = error as NSError? {
            let errCode = nsErr.code
            // F3: On-device model not cached (kAFAssistantErrorDomain 1101/1107/1110) within 2.0s with 0 partials
            let shouldRetryCloud: Bool = stateLock.withLock { st in
                guard st.activeSessionId == sessionId,
                      st.recognitionGeneration == generation,
                      !st.isStopping,
                      st.onDevice,
                      !st.retriedCloudFallback,
                      st.committedSegments.isEmpty,
                      st.currentSegmentText.isEmpty,
                      (ProcessInfo.processInfo.systemUptime - st.startUptime) < 2.0 else {
                    return false
                }
                if errCode == 1101 || errCode == 1107 || errCode == 1110 || errCode == 203 {
                    st.retriedCloudFallback = true
                    st.onDevice = false
                    return true
                }
                return false
            }
            if shouldRetryCloud {
                controlQueue.async { [weak self] in
                    guard let self else { return }
                    let snap = self.stateLock.withLock { ($0.activeMode, $0.localeIdentifier, $0.contextualStrings) }
                    self.teardownLegacySpeechOnly()
                    _ = self.startLegacySFSpeechSegment(
                        sessionId: sessionId,
                        mode: snap.0,
                        localeIdentifier: snap.1,
                        contextualStrings: snap.2,
                        preferOnDevice: false
                    )
                }
            }
        }

        _ = isFinal
    }

    private func handleIOS26Partial(
        sessionId: String,
        mode: String,
        transcript: String,
        volatileTail: String,
        segmentIndex: Int
    ) {
        let stillActive = stateLock.withLock { st in
            guard st.activeSessionId == sessionId else { return false }
            st.currentSegmentText = transcript
            st.segmentCount = max(1, segmentIndex)
            return true
        }
        guard stillActive, !transcript.isEmpty else { return }
        emitDict([
            "type": "speech.partial",
            "sessionId": sessionId,
            "mode": mode,
            "transcript": transcript,
            "volatileTail": volatileTail,
            "segmentIndex": segmentIndex,
        ])
    }

    private func scheduleRolloverTimer(sessionId: String) {
        rolloverTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: controlQueue)
        timer.schedule(deadline: .now() + 48.0, repeating: 48.0)
        timer.setEventHandler { [weak self] in
            self?.performSeamless48sRollover(sessionId: sessionId)
        }
        rolloverTimer = timer
        timer.resume()
    }

    private func performSeamless48sRollover(sessionId: String) {
        let info: (NativeSpeechMode, String, [String], Bool)? = stateLock.withLock { st in
            guard st.activeSessionId == sessionId, !st.isStopping else { return nil }
            if !st.currentSegmentText.isEmpty {
                st.committedSegments.append(st.currentSegmentText)
                st.currentSegmentText = ""
            }
            st.segmentCount += 1
            // Invalidate prior task callbacks immediately before stopping old task (`MW-047`).
            st.recognitionGeneration &+= 1
            return (st.activeMode, st.localeIdentifier, st.contextualStrings, st.preferOnDevice && !st.retriedCloudFallback)
        }
        guard let info else { return }

        let oldReqBox: SendableBox<SFSpeechAudioBufferRecognitionRequest?> = targetsLock.withLock { targets in
            let prev = targets.recognitionRequest
            targets.recognitionRequest = nil
            return SendableBox(value: prev)
        }
        let oldTask = recognitionTask
        recognitionTask = nil

        _ = startLegacySFSpeechSegment(
            sessionId: sessionId,
            mode: info.0,
            localeIdentifier: info.1,
            contextualStrings: info.2,
            preferOnDevice: info.3
        )

        oldReqBox.value?.endAudio()
        oldTask?.finish()
    }

    private func scheduleMaxDurationTimer(sessionId: String, maxDurationSec: Double) {
        maxDurationTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: controlQueue)
        timer.schedule(deadline: .now() + maxDurationSec)
        timer.setEventHandler { [weak self] in
            Task { [weak self] in
                await self?.stop(sessionId: sessionId)
            }
        }
        maxDurationTimer = timer
        timer.resume()
    }

    private func scheduleWarmKeepAliveDeactivation() {
        keepAliveTimer?.cancel()
        let timer = DispatchSource.makeTimerSource(queue: controlQueue)
        timer.schedule(deadline: .now() + 1.5)
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            let active = self.stateLock.withLock { $0.activeSessionId != nil }
            guard !active else { return }
            NativeAudioSession.setSpeechEngineHoldingSession(false)
            // Restore A2DP `.playback` category & deactivate HFP cleanly (`MW-047`).
            NativeAudioSession.restorePlaybackAndDeactivate()
        }
        keepAliveTimer = timer
        timer.resume()
    }

    private func teardownLegacySpeechOnly() {
        stateLock.withLock { $0.recognitionGeneration &+= 1 }
        let oldReqBox: SendableBox<SFSpeechAudioBufferRecognitionRequest?> = targetsLock.withLock { targets in
            let prev = targets.recognitionRequest
            targets.recognitionRequest = nil
            return SendableBox(value: prev)
        }
        oldReqBox.value?.endAudio()
        recognitionTask?.cancel()
        recognitionTask = nil
    }

    private func configureAudioSessionIfNeeded(activate: Bool) -> Bool {
        let session = AVAudioSession.sharedInstance()
        let btOptions: AVAudioSession.CategoryOptions
        #if compiler(>=6.2)
        if #available(iOS 26.0, *) {
            btOptions = [.defaultToSpeaker, .allowBluetoothHFP, .allowBluetoothA2DP]
        } else {
            btOptions = [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP]
        }
        #else
        btOptions = [.defaultToSpeaker, .allowBluetooth, .allowBluetoothA2DP]
        #endif

        var categoryConfigured = false
        do {
            try session.setCategory(.playAndRecord, mode: .spokenAudio, options: btOptions)
            categoryConfigured = true
        } catch {
            Self.logger.warning(
                "AVAudioSession(.spokenAudio+BT) rejected (\(error.localizedDescription, privacy: .public)); retrying fallback"
            )
        }
        if !categoryConfigured {
            do {
                try session.setCategory(.playAndRecord, mode: .default, options: [.defaultToSpeaker])
                categoryConfigured = true
            } catch {
                do {
                    try session.setCategory(.playAndRecord, mode: .default, options: [])
                    categoryConfigured = true
                } catch {
                    Self.logger.error(
                        "AVAudioSession(.playAndRecord) failed across all fallbacks: \(error.localizedDescription, privacy: .public)"
                    )
                    return false
                }
            }
        }
        try? session.setAllowHapticsAndSystemSoundsDuringRecording(true)
        if activate {
            do {
                try session.setActive(true, options: [])
            } catch {
                Self.logger.error(
                    "AVAudioSession.setActive(true) failed: \(error.localizedDescription, privacy: .public)"
                )
                return false
            }
        }
        return true
    }

    // MARK: - Interruption, Route Change & Media Services Reset Resilience (MW-047)

    private func installAudioSessionObservers() {
        let nc = NotificationCenter.default

        let interruptionObs = nc.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: nil,
            queue: nil
        ) { [weak self] note in
            let typeRaw = (note.userInfo?[AVAudioSessionInterruptionTypeKey] as? NSNumber)?.uintValue
            guard typeRaw == AVAudioSession.InterruptionType.began.rawValue else { return }
            self?.handleExternalInterruption(reason: "interrupted", userMessage: "录音被系统打断，已保留刚才说的话")
        }
        observers.append(interruptionObs)

        let routeObs = nc.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: nil,
            queue: nil
        ) { [weak self] note in
            let reasonRaw = (note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? NSNumber)?.uintValue ?? 0
            // Stop active capture ONLY when the active input device disappears (`oldDeviceUnavailable`),
            // never on `newDeviceAvailable` (which CoreAudio / BlackHole 2ch / AirPods emit on stream activation).
            if reasonRaw == AVAudioSession.RouteChangeReason.oldDeviceUnavailable.rawValue {
                self?.handleRouteOrReset(reallocateEngine: false)
            }
        }
        observers.append(routeObs)

        let resetObs = nc.addObserver(
            forName: AVAudioSession.mediaServicesWereResetNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            self?.handleRouteOrReset(reallocateEngine: true)
        }
        observers.append(resetObs)
    }

    private func handleExternalInterruption(reason: String, userMessage: String) {
        controlQueue.async { [weak self] in
            guard let self else { return }
            self.readyFallbackTimer?.cancel()
            self.readyFallbackTimer = nil
            self.keepAliveTimer?.cancel()
            self.keepAliveTimer = nil

            let snapshot: (String, String, String, URL?)? = self.stateLock.withLock { st in
                guard let sid = st.activeSessionId, !st.isStopping else { return nil }
                st.activeSessionId = nil
                st.engineStarted = false
                st.speechReadyEmitted = false
                st.isStopping = false
                let recURL = st.recordingFileURL
                st.recordingFileURL = nil
                let partial = (st.committedSegments + (st.currentSegmentText.isEmpty ? [] : [st.currentSegmentText]))
                    .joined()
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                return (sid, st.activeMode.rawValue, partial, recURL)
            }
            guard let snapshot else {
                NativeAudioSession.setSpeechEngineHoldingSession(false)
                NativeAudioSession.restorePlaybackAndDeactivate()
                return
            }

            self.rolloverTimer?.cancel()
            self.rolloverTimer = nil
            self.maxDurationTimer?.cancel()
            self.maxDurationTimer = nil

            self.mailboxLock.withLock { box in
                box.acceptingSessionId = nil
                box.ring.removeAll()
            }
            self.audioEngine.inputNode.removeTap(onBus: 0)
            self.audioEngine.stop()
            self.audioEngine.reset()
            self.teardownLegacySpeechOnly()

            let oldTargets = self.clearTapTargets()
            #if compiler(>=6.2)
            if #available(iOS 26.0, *), let drv = oldTargets.ios26DriverBox as? IOS26SpeechAnalyzerDriver {
                drv.cancel()
            }
            #endif

            self.fileWriteQueue.async { [weak self] in
                self?.closeAudioFileOnFileQueue()
                // Clean up orphaned interrupted `.m4a` so unuploaded plaintext audio never lingers (`MW-010`/`MW-047`).
                NativeAudioStore.shared.discard(sessionId: snapshot.0)
                if let recURL = snapshot.3 {
                    try? FileManager.default.removeItem(at: recURL)
                }
            }
            NativeAudioSession.setSpeechEngineHoldingSession(false)
            NativeAudioSession.restorePlaybackAndDeactivate()

            self.emitDict([
                "type": "speech.error",
                "sessionId": snapshot.0,
                "mode": snapshot.1,
                "code": reason,
                "message": userMessage,
                "partialTranscript": snapshot.2,
            ])
            self.emitDict([
                "type": "audio.interrupted",
                "sessionId": snapshot.0,
                "reason": reason,
            ])
        }
    }

    private func handleRouteOrReset(reallocateEngine: Bool) {
        if reallocateEngine {
            // Media services reset invalidates the active audio graph; tear down cleanly with zero orphan files,
            // then reallocate AVAudioEngine serialized on `controlQueue` (`MW-047`).
            handleExternalInterruption(reason: "media_services_reset", userMessage: "音频服务已重置，已保留刚才说的话")
            controlQueue.async { [weak self] in
                guard let self else { return }
                self.clearTapTargets()
                self.audioEngine.stop()
                self.audioEngine.reset()
                self.audioEngine = AVAudioEngine()
                self.fileWriteQueue.async { [weak self] in
                    self?.closeAudioFileOnFileQueue()
                }
            }
            return
        }

        // Bluetooth HFP disconnect or route change: serialize `stop()` BEFORE clearing converters & restoring A2DP!
        let activeSid = stateLock.withLock { $0.activeSessionId }
        if let activeSid {
            Task { [weak self] in
                guard let self else { return }
                await self.stop(sessionId: activeSid)
                self.controlQueue.async { [weak self] in
                    guard let self else { return }
                    self.targetsLock.withLock { targets in
                        targets.speechConverter = nil
                    }
                    self.fileWriteQueue.async { [weak self] in
                        self?.fileConverter = nil
                    }
                    let stillIdle = self.stateLock.withLock { $0.activeSessionId == nil }
                    if stillIdle {
                        NativeAudioSession.setSpeechEngineHoldingSession(false)
                        NativeAudioSession.restorePlaybackAndDeactivate()
                    }
                }
            }
        } else {
            controlQueue.async { [weak self] in
                guard let self else { return }
                self.targetsLock.withLock { targets in
                    targets.speechConverter = nil
                }
                self.fileWriteQueue.async { [weak self] in
                    self?.fileConverter = nil
                }
                NativeAudioSession.setSpeechEngineHoldingSession(false)
                NativeAudioSession.restorePlaybackAndDeactivate()
            }
        }
    }

    private func emitDict(_ dict: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
              let json = String(data: data, encoding: .utf8) else {
            return
        }
        emitRawJSON(json)
    }
}
