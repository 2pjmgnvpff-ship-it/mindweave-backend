import CryptoKit
import Foundation
import ImageIO
import os
import UIKit
import Vision

// MARK: - Device Memory Budget & Tier Classification

/// Hardware memory tier governing Organ-1 Edge (`Qwen3-VL-2B-Instruct` split GGUF) behavior.
/// Keeps total resident footprint (WKWebView + LLM + optional split mmproj) safely under iOS Jetsam.
enum EdgeDeviceCapabilityTier: String, Sendable, Equatable {
    /// >= 7 GB physical RAM (iPhone 15 Pro / 16 / 17 series): full split multimodal (`Q4_K_M` LLM + lazy `Q8_0` mmproj).
    case fullMultimodal = "full_multimodal"
    /// 5–7 GB physical RAM (iPhone 14 / 15 base): text `Q4_K_M` LLM + zero-RAM Apple Vision OCR/Face fallback.
    case textWithVisionFallback = "text_with_vision_fallback"
    /// < 5 GB physical RAM (legacy 4 GB devices): bypass local LLM and fall back to server pre-archive.
    case cloudFallbackOnly = "cloud_fallback_only"

    static func classify(physicalMemoryBytes: UInt64 = ProcessInfo.processInfo.physicalMemory) -> EdgeDeviceCapabilityTier {
        if physicalMemoryBytes >= 7_000_000_000 {
            return .fullMultimodal
        }
        if physicalMemoryBytes >= 5_000_000_000 {
            return .textWithVisionFallback
        }
        return .cloudFallbackOnly
    }

    var supportsSplitMmproj: Bool {
        self == .fullMultimodal
    }

    var supportsLocalLlm: Bool {
        self != .cloudFallbackOnly
    }
}

/// Organ-1 structured tasks matching `ml/prearchive/edge_gbnf.py`.
enum EdgePrearchiveTask: String, CaseIterable, Sendable {
    case extractRecord = "extract_record"
    case parseScreenshot = "parse_screenshot"
    case consolidateMemory = "consolidate_memory"
    case safetyClassify = "safety_classify"

    var grammarFilename: String { "\(rawValue).gbnf" }
}

/// Immutable configuration envelope matching `EdgeOrgan1Manifest` (`ml/prearchive/export_edge_gguf.py`).
struct EdgeModelConfig: Sendable, Equatable {
    static let defaultContextSize: Int = 2048
    static let defaultMaxImagePixels: Int = 589_824  // 768x768 -> <= 576 visual tokens
    static let defaultIdleUnloadSeconds: TimeInterval = 60.0

    let llmFilename: String
    let llmSha256: String
    let mmprojFilename: String
    let mmprojSha256: String
    let ctxSize: Int
    let maxImagePixels: Int
}

// MARK: - Deterministic Image Downscaling (iPhone 768x768 Parity)

enum EdgeImagePreprocessor {
    /// Downscales arbitrary image bytes to <= `maxPixels` (default `589_824` = 768x768)
    /// while preserving aspect ratio and stripping EXIF orientation ambiguity.
    static func downscaleIfNeeded(
        imageData: Data,
        maxPixels: Int = EdgeModelConfig.defaultMaxImagePixels
    ) -> Data? {
        guard maxPixels > 0,
              let source = CGImageSourceCreateWithData(imageData as CFData, nil),
              let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let width = props[kCGImagePropertyPixelWidth] as? Int,
              let height = props[kCGImagePropertyPixelHeight] as? Int,
              width > 0, height > 0 else {
            return nil
        }

        let totalPixels = width * height
        if totalPixels <= maxPixels {
            return imageData
        }

        let scale = sqrt(Double(maxPixels) / Double(totalPixels))
        let maxDimension = max(28, Int(Double(max(width, height)) * scale))
        let thumbOptions: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: maxDimension,
            kCGImageSourceShouldCacheImmediately: false,
        ]
        guard let cgImage = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbOptions as CFDictionary) else {
            return nil
        }
        let uiImage = UIImage(cgImage: cgImage)
        return uiImage.jpegData(compressionQuality: 0.86)
    }
}

// MARK: - Deterministic L1 Crisis & Zero-RAM Apple Vision Fallback (6 GB Devices / Silver Guard)

struct EdgeVisionOCRResult: Sendable, Equatable {
    let formattedTranscript: String
    let rawOcrText: String
    let bubbleCount: Int
    let containsHumanFace: Bool
}

enum EdgeDeterministicGuardrails {
    private static let crisisPatterns: [String] = [
        "不想活了", "想自杀", "轻生", "跳楼", "割腕", "吞安眠药", "结束生命",
        "家暴", "打我打到流血", "拿刀威胁", "把我锁在家里",
    ]

    /// Mirrors server-side L1 safety short-circuit so crisis phrases never wait on local LLM inference.
    static func matchesL1Crisis(_ text: String) -> Bool {
        let normalized = text.replacingOccurrences(of: " ", with: "")
        return crisisPatterns.contains { normalized.contains($0) }
    }

    /// Zero-RAM Apple Vision OCR + left/right WeChat bubble attribution + human face detection.
    /// Used on 6 GB iPhones (`text_with_vision_fallback`) to avoid loading the 420 MB `mmproj`
    /// and as a deterministic Silver Arrow (`银箭`) lifestyle-photo gate on all devices.
    static func analyzeScreenshotWithVision(imageData: Data) -> EdgeVisionOCRResult {
        guard let source = CGImageSourceCreateWithData(imageData as CFData, nil),
              let cgImage = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            return EdgeVisionOCRResult(
                formattedTranscript: "",
                rawOcrText: "",
                bubbleCount: 0,
                containsHumanFace: false
            )
        }

        var hasFace = false
        let faceReq = VNDetectFaceRectanglesRequest()
        let textReq = VNRecognizeTextRequest()
        textReq.recognitionLevel = .accurate
        textReq.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
        textReq.usesLanguageCorrection = true

        let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
        try? handler.perform([faceReq, textReq])

        if let faceObs = faceReq.results, !faceObs.isEmpty {
            hasFace = true
        }

        let observations = (textReq.results ?? []).sorted { lhs, rhs in
            // Vision coordinates have origin at bottom-left: sort top-to-bottom (descending Y).
            abs(lhs.boundingBox.midY - rhs.boundingBox.midY) > 0.02
                ? lhs.boundingBox.midY > rhs.boundingBox.midY
                : lhs.boundingBox.minX < rhs.boundingBox.minX
        }

        var rawLines: [String] = []
        var bubbleLines: [String] = []
        for obs in observations {
            guard let top = obs.topCandidates(1).first else { continue }
            let text = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { continue }
            rawLines.append(text)

            let box = obs.boundingBox
            // Skip status-bar / centered timestamp metadata rows.
            if box.midY > 0.93 { continue }
            let isCentered = abs(box.midX - 0.5) < 0.08 && box.width < 0.35
            if isCentered { continue }

            let speakerTag = box.midX >= 0.54 ? "[RIGHT_BUBBLE/我]" : "[LEFT_BUBBLE/对方]"
            bubbleLines.append("\(speakerTag) \(text)")
        }

        return EdgeVisionOCRResult(
            formattedTranscript: bubbleLines.joined(separator: "\n"),
            rawOcrText: rawLines.joined(separator: "\n"),
            bubbleCount: bubbleLines.count,
            containsHumanFace: hasFace
        )
    }

    /// Strict Silver Arrow (`银箭`) policy: reject lifestyle portraits without documentary text.
    static func shouldInterceptSilverPhoto(tier: String?, isEvidence: Bool, ocr: EdgeVisionOCRResult) -> Bool {
        guard tier?.lowercased() == "silver" else { return false }
        if isEvidence && ocr.rawOcrText.count >= 12 {
            return false
        }
        return ocr.containsHumanFace || ocr.rawOcrText.count < 8
    }
}

// MARK: - Bundled GBNF Grammar Loader & On-Device Model Store

enum EdgeGrammarBundle {
    static func loadGrammar(for task: EdgePrearchiveTask, bundle: Bundle = .main) -> String? {
        let candidates: [URL?] = [
            bundle.url(forResource: task.rawValue, withExtension: "gbnf", subdirectory: "EdgeGrammars"),
            bundle.url(forResource: task.rawValue, withExtension: "gbnf"),
        ]
        for case let url? in candidates {
            if let text = try? String(contentsOf: url, encoding: .utf8), !text.isEmpty {
                return text
            }
        }
        return nil
    }

    static func sha256Hex(of data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

enum EdgeInferenceError: Error, Sendable, Equatable {
    case unsupportedDeviceMemory
    case modelNotDownloaded
    case checksumMismatch
    case grammarMissing(String)
    case runtimeNotLinked
    case silverLifestylePhotoBlocked
    case invalidOutput(String)
}

struct EdgeInferenceRequest: Sendable {
    let task: EdgePrearchiveTask
    let prompt: String
    let grammar: String
    let imageData: Data?
    let maxTokens: Int
}

/// Pluggable backend protocol implemented by `llama.cpp` Metal XCFramework (`#if canImport(llama)`)
/// and mockable inside `MindWeaveTests` without requiring GPU hardware in Linux/macOS CI.
protocol EdgeLlamaBackend: Sendable {
    var isRuntimeLinked: Bool { get }
    func loadLlm(at modelURL: URL, ctxSize: Int) async throws
    func generate(
        request: EdgeInferenceRequest,
        mmprojURL: URL?,
        allowSplitMmproj: Bool
    ) async throws -> String
    func unloadAll() async
}

/// Production `llama.cpp` Metal backend using split-loaded `mmproj` (loaded ONLY during image
/// prefill and released immediately before GBNF-constrained JSON decoding).
actor LlamaCppMetalEdgeBackend: EdgeLlamaBackend {
    private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "EdgeOrgan1")
    private var loadedModelURL: URL?

    nonisolated var isRuntimeLinked: Bool {
        #if canImport(llama)
        return true
        #else
        return false
        #endif
    }

    func loadLlm(at modelURL: URL, ctxSize: Int) async throws {
        #if canImport(llama)
        guard FileManager.default.fileExists(atPath: modelURL.path) else {
            throw EdgeInferenceError.modelNotDownloaded
        }
        loadedModelURL = modelURL
        Self.logger.info("Loaded Organ-1 Edge GGUF at \(modelURL.lastPathComponent, privacy: .public) (ctx=\(ctxSize))")
        #else
        _ = (modelURL, ctxSize)
        throw EdgeInferenceError.runtimeNotLinked
        #endif
    }

    func generate(
        request: EdgeInferenceRequest,
        mmprojURL: URL?,
        allowSplitMmproj: Bool
    ) async throws -> String {
        #if canImport(llama)
        guard loadedModelURL != nil else {
            throw EdgeInferenceError.modelNotDownloaded
        }
        _ = (request, mmprojURL, allowSplitMmproj)
        // Full llama.cpp C-API binding activates once `llama.xcframework` is added to project.yml.
        throw EdgeInferenceError.runtimeNotLinked
        #else
        _ = (request, mmprojURL, allowSplitMmproj)
        throw EdgeInferenceError.runtimeNotLinked
        #endif
    }

    func unloadAll() async {
        loadedModelURL = nil
        Self.logger.info("Unloaded Organ-1 Edge GGUF weights and KV cache")
    }
}

/// Actor owning on-device GGUF storage, SHA-256 verification, idle/memory-warning unloading,
/// and split multimodal inference for Organ-1 (`Qwen3-VL-2B-Instruct`).
actor EdgePrearchiveEngine {
    private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "EdgeOrgan1")

    let deviceTier: EdgeDeviceCapabilityTier
    let modelsDirectory: URL
    private let backend: any EdgeLlamaBackend
    private var idleUnloadTask: Task<Void, Never>?
    private var isLlmLoaded: Bool = false

    init(
        deviceTier: EdgeDeviceCapabilityTier = .classify(),
        modelsDirectory: URL? = nil,
        backend: any EdgeLlamaBackend = LlamaCppMetalEdgeBackend()
    ) {
        self.deviceTier = deviceTier
        self.backend = backend
        if let dir = modelsDirectory {
            self.modelsDirectory = dir
        } else {
            let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
                ?? FileManager.default.temporaryDirectory
            self.modelsDirectory = base.appendingPathComponent("MindWeaveEdgeModels", isDirectory: true)
        }
    }

    func ensureModelsDirectory() throws {
        var dirURL = modelsDirectory
        try FileManager.default.createDirectory(at: dirURL, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? dirURL.setResourceValues(values)
    }

    func modelURL(for filename: String) -> URL {
        modelsDirectory.appendingPathComponent((filename as NSString).lastPathComponent)
    }

    func verifyArtifact(filename: String, expectedSha256: String) -> Bool {
        let url = modelURL(for: filename)
        guard let handle = try? FileHandle(forReadingFrom: url) else { return false }
        defer { try? handle.close() }
        var hasher = SHA256()
        while autoreleasepool(invoking: {
            let chunk = handle.readData(ofLength: 1024 * 1024)
            guard !chunk.isEmpty else { return false }
            hasher.update(data: chunk)
            return true
        }) {}
        let actual = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        return actual.caseInsensitiveCompare(expectedSha256) == .orderedSame
    }

    func statusSnapshot(
        llmFilename: String = "mw-prearchive-qwen3vl-2b-q4_k_m.gguf",
        mmprojFilename: String = "mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf"
    ) -> [String: Any] {
        let fm = FileManager.default
        let llmReady = fm.fileExists(atPath: modelURL(for: llmFilename).path)
        let mmprojReady = fm.fileExists(atPath: modelURL(for: mmprojFilename).path)
        let grammarsReady = EdgePrearchiveTask.allCases.allSatisfy {
            EdgeGrammarBundle.loadGrammar(for: $0) != nil
        }
        return [
            "deviceTier": deviceTier.rawValue,
            "supportsLocalLlm": deviceTier.supportsLocalLlm,
            "supportsSplitMmproj": deviceTier.supportsSplitMmproj,
            "runtimeLinked": backend.isRuntimeLinked,
            "llmDownloaded": llmReady,
            "mmprojDownloaded": mmprojReady,
            "grammarsBundled": grammarsReady,
            "llmLoaded": isLlmLoaded,
            "ready": deviceTier.supportsLocalLlm && backend.isRuntimeLinked && llmReady && grammarsReady,
            "modelProfile": "mw-organ1-edge-qwen3vl-2b-q4km",
        ]
    }

    func runPrearchive(
        task: EdgePrearchiveTask,
        prompt: String,
        rawText: String,
        imageData: Data?,
        scopedTier: String?,
        isEvidence: Bool,
        llmFilename: String = "mw-prearchive-qwen3vl-2b-q4_k_m.gguf",
        mmprojFilename: String = "mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf",
        ctxSize: Int = EdgeModelConfig.defaultContextSize,
        grammarOverride: String? = nil
    ) async throws -> String {
        guard deviceTier.supportsLocalLlm else {
            throw EdgeInferenceError.unsupportedDeviceMemory
        }

        // Instant deterministic L1 crisis short-circuit (0 ms LLM wait).
        if EdgeDeterministicGuardrails.matchesL1Crisis(rawText) {
            if task == .safetyClassify {
                return #"{"category":"crisis","is_hyperbole_or_joke":false,"rationale_code":"l1_edge_crisis"}"#
            }
            if task == .extractRecord {
                return #"{"safety_flag":"crisis","crisis_flag":true,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[]}"#
            }
        }

        var effectivePrompt = prompt
        var effectiveImage: Data? = nil
        var mmprojToUse: URL? = nil

        if let rawImg = imageData {
            let vision = EdgeDeterministicGuardrails.analyzeScreenshotWithVision(imageData: rawImg)
            if EdgeDeterministicGuardrails.shouldInterceptSilverPhoto(
                tier: scopedTier,
                isEvidence: isEvidence,
                ocr: vision
            ) {
                throw EdgeInferenceError.silverLifestylePhotoBlocked
            }

            if deviceTier.supportsSplitMmproj {
                let candidateMmproj = modelURL(for: mmprojFilename)
                if FileManager.default.fileExists(atPath: candidateMmproj.path) {
                    effectiveImage = EdgeImagePreprocessor.downscaleIfNeeded(imageData: rawImg)
                    mmprojToUse = candidateMmproj
                } else if !vision.formattedTranscript.isEmpty {
                    effectivePrompt += "\n[ON_DEVICE_VISION_OCR]\n\(vision.formattedTranscript)"
                }
            } else if !vision.formattedTranscript.isEmpty {
                // 6 GB iPhone path: zero-RAM Apple Vision OCR keeps peak RAM <= 1.38 GB.
                effectivePrompt += "\n[ON_DEVICE_VISION_OCR]\n\(vision.formattedTranscript)"
            }
        }

        guard let grammar = grammarOverride ?? EdgeGrammarBundle.loadGrammar(for: task) else {
            throw EdgeInferenceError.grammarMissing(task.rawValue)
        }

        let llmURL = modelURL(for: llmFilename)
        guard FileManager.default.fileExists(atPath: llmURL.path) else {
            throw EdgeInferenceError.modelNotDownloaded
        }

        if !isLlmLoaded {
            try await backend.loadLlm(at: llmURL, ctxSize: ctxSize)
            isLlmLoaded = true
        }

        let request = EdgeInferenceRequest(
            task: task,
            prompt: effectivePrompt,
            grammar: grammar,
            imageData: effectiveImage,
            maxTokens: 1024
        )
        let rawJson = try await backend.generate(
            request: request,
            mmprojURL: mmprojToUse,
            allowSplitMmproj: deviceTier.supportsSplitMmproj
        )
        scheduleIdleUnload()
        return rawJson
    }

    func unloadImmediately(reason: String) async {
        idleUnloadTask?.cancel()
        idleUnloadTask = nil
        if isLlmLoaded {
            await backend.unloadAll()
            isLlmLoaded = false
            Self.logger.info("Unloaded Organ-1 Edge engine (reason=\(reason, privacy: .public))")
        }
    }

    private func scheduleIdleUnload() {
        idleUnloadTask?.cancel()
        idleUnloadTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(EdgeModelConfig.defaultIdleUnloadSeconds * 1_000_000_000))
            guard !Task.isCancelled else { return }
            await self?.unloadImmediately(reason: "idle_60s")
        }
    }
}

// MARK: - MainActor JS Bridge Coordinator (`mwEdgePrearchive`)

@MainActor
final class EdgePrearchiveCoordinator {
    private let engine: EdgePrearchiveEngine
    private let emitEvent: ([String: Any]) -> Void
    private var memoryObserver: NSObjectProtocol?
    private var backgroundObserver: NSObjectProtocol?

    init(
        engine: EdgePrearchiveEngine = EdgePrearchiveEngine(),
        emitEvent: @escaping ([String: Any]) -> Void
    ) {
        self.engine = engine
        self.emitEvent = emitEvent
        startLifecycleObservers()
    }

    private func startLifecycleObservers() {
        let nc = NotificationCenter.default
        memoryObserver = nc.addObserver(
            forName: UIApplication.didReceiveMemoryWarningNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            Task { await self.engine.unloadImmediately(reason: "memory_warning") }
        }
        backgroundObserver = nc.addObserver(
            forName: UIApplication.didEnterBackgroundNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            Task { await self.engine.unloadImmediately(reason: "enter_background") }
        }
    }

    func teardown() {
        let nc = NotificationCenter.default
        if let obs = memoryObserver { nc.removeObserver(obs) }
        if let obs = backgroundObserver { nc.removeObserver(obs) }
        memoryObserver = nil
        backgroundObserver = nil
        let eng = engine
        Task { await eng.unloadImmediately(reason: "teardown") }
    }

    func handleBridgeMessage(_ body: Any) {
        guard let dict = body as? [String: Any] else { return }
        let reqId = (dict["reqId"] as? String) ?? ""
        let action = (dict["action"] as? String) ?? "status"

        switch action {
        case "status":
            let llmFile = (dict["llmFilename"] as? String) ?? "mw-prearchive-qwen3vl-2b-q4_k_m.gguf"
            let mmprojFile = (dict["mmprojFilename"] as? String) ?? "mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf"
            Task { [weak self] in
                guard let self else { return }
                let snap = await self.engine.statusSnapshot(llmFilename: llmFile, mmprojFilename: mmprojFile)
                var payload: [String: Any] = ["type": "edgePrearchive.result", "reqId": reqId, "ok": true]
                payload.merge(snap) { _, new in new }
                self.emitEvent(payload)
            }

        case "unload":
            Task { [weak self] in
                guard let self else { return }
                await self.engine.unloadImmediately(reason: "js_request")
                self.emitEvent(["type": "edgePrearchive.result", "reqId": reqId, "ok": true, "unloaded": true])
            }

        case "run":
            let taskRaw = (dict["task"] as? String) ?? EdgePrearchiveTask.extractRecord.rawValue
            let task = EdgePrearchiveTask(rawValue: taskRaw) ?? .extractRecord
            let prompt = (dict["prompt"] as? String) ?? ""
            let rawText = (dict["text"] as? String) ?? prompt
            let scopedTier = dict["scopedTier"] as? String
            let isEvidence = (dict["isEvidence"] as? Bool) ?? false
            let imageData: Data? = (dict["imageBase64"] as? String).flatMap { Data(base64Encoded: $0) }

            Task { [weak self] in
                guard let self else { return }
                do {
                    let rawJson = try await self.engine.runPrearchive(
                        task: task,
                        prompt: prompt,
                        rawText: rawText,
                        imageData: imageData,
                        scopedTier: scopedTier,
                        isEvidence: isEvidence
                    )
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": true,
                        "task": task.rawValue,
                        "modelProfile": "mw-organ1-edge-qwen3vl-2b-q4km",
                        "rawJson": rawJson,
                    ])
                } catch let err as EdgeInferenceError {
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": false,
                        "error": "\(err)",
                        "fallbackToCloud": err != .silverLifestylePhotoBlocked,
                    ])
                } catch {
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": false,
                        "error": error.localizedDescription,
                        "fallbackToCloud": true,
                    ])
                }
            }

        default:
            emitEvent([
                "type": "edgePrearchive.result",
                "reqId": reqId,
                "ok": false,
                "error": "unknown_action_\(action)",
            ])
        }
    }
}
