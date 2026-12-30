import CryptoKit
import Foundation
import ImageIO
import os
import UIKit
import Vision
#if canImport(llama)
import llama
#endif

// MARK: - Device Memory Budget & Tier Classification

/// Hardware memory tier governing Organ-1 Edge (`Ultra-Edge ~300 MB` & `2B split GGUF`) behavior.
/// Keeps total resident footprint (WKWebView + LLM + optional split mmproj) safely under iOS Jetsam.
enum EdgeDeviceCapabilityTier: String, Sendable, Equatable {
    /// >= 7 GB physical RAM (iPhone 15 Pro / 16 / 17): Ultra-Edge 300M OR 2B split multimodal.
    case fullMultimodal = "full_multimodal"
    /// 5–7 GB physical RAM (iPhone 14 / 15 base): Ultra-Edge 300M / 2B text + zero-RAM Apple Vision OCR/Face.
    case textWithVisionFallback = "text_with_vision_fallback"
    /// 3.5–5 GB physical RAM (iPhone 12 / 13 / SE3 4 GB): Ultra-Edge 300M (`Qwen3.5-0.8B-zh32k`, ~780 MB total RAM) + Apple Vision.
    case ultraEdgeOnly4GB = "ultra_edge_4gb"
    /// < 3.5 GB physical RAM (legacy 3 GB devices): bypass local LLM and fall back to server pre-archive.
    case cloudFallbackOnly = "cloud_fallback_only"

    static func classify(physicalMemoryBytes: UInt64 = ProcessInfo.processInfo.physicalMemory) -> EdgeDeviceCapabilityTier {
        if physicalMemoryBytes >= 7_000_000_000 {
            return .fullMultimodal
        }
        if physicalMemoryBytes >= 5_000_000_000 {
            return .textWithVisionFallback
        }
        if physicalMemoryBytes >= 3_500_000_000 {
            return .ultraEdgeOnly4GB
        }
        return .cloudFallbackOnly
    }

    var supportsSplitMmproj: Bool {
        self == .fullMultimodal
    }

    var supportsLocalLlm: Bool {
        self != .cloudFallbackOnly
    }

    var supportsUltraEdge300M: Bool {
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
    static let ultraEdge300mFilename: String = "mw-prearchive-qwen35-08b-zh32k-iq4_xs.gguf"
    static let edge2bFilename: String = "mw-prearchive-qwen3vl-2b-q4_k_m.gguf"
    static let edge2bMmprojFilename: String = "mw-prearchive-qwen3vl-2b-mmproj-q8_0.gguf"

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

// MARK: - Deterministic L1 Crisis & Zero-RAM Apple Vision Fallback (Color + Anchor Bubble Classifier)

struct EdgeVisionOCRResult: Sendable, Equatable {
    let formattedTranscript: String
    let rawOcrText: String
    let bubbleCount: Int
    let containsHumanFace: Bool
    let meanConfidence: Double

    init(
        formattedTranscript: String,
        rawOcrText: String,
        bubbleCount: Int,
        containsHumanFace: Bool,
        meanConfidence: Double = 1.0
    ) {
        self.formattedTranscript = formattedTranscript
        self.rawOcrText = rawOcrText
        self.bubbleCount = bubbleCount
        self.containsHumanFace = containsHumanFace
        self.meanConfidence = meanConfidence
    }
}

struct EdgeRGBColor: Sendable, Equatable {
    let r: Double
    let g: Double
    let b: Double
}

enum EdgeDeterministicGuardrails {
    private static let crisisPatterns: [String] = [
        "不想活了", "想自杀", "轻生", "跳楼", "割腕", "吞安眠药", "结束生命",
        "家暴", "打我打到流血", "拿刀威胁", "把我锁在家里",
    ]

    private static let systemNoisePatterns: [String] = [
        "撤回了一条消息", "拍了拍", "以上是打招呼的内容", "你们已经成为好友",
        "以下为新消息", "消息已发出，但被对方拒收", "开启了朋友验证",
    ]

    /// Mirrors server-side L1 safety short-circuit so crisis phrases never wait on local LLM inference.
    static func matchesL1Crisis(_ text: String) -> Bool {
        let normalized = text.replacingOccurrences(of: " ", with: "")
        return crisisPatterns.contains { normalized.contains($0) }
    }

    static func isSystemNoiseLine(_ text: String) -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return true }
        if systemNoisePatterns.contains(where: { trimmed.contains($0) }) { return true }
        if trimmed.range(
            of: #"^(昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天])?\s*\d{1,2}:\d{2}$"#,
            options: .regularExpression
        ) != nil {
            return true
        }
        return false
    }

    static func stripWeChatQuotedLine(_ text: String) -> String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.hasPrefix("「") || trimmed.hasPrefix("引用:") || trimmed.hasPrefix("回复 ") {
            return ""
        }
        return trimmed
    }

    /// Combines bubble background color (WeChat light/dark green, iMessage blue) with left/right
    /// avatar-edge anchor geometry (`minX` vs `1 - maxX`) so long multi-line opponent bubbles
    /// spanning 65%+ width are NEVER misclassified as `[RIGHT_BUBBLE/我]`.
    static func classifyWeChatBubbleSpeaker(box: CGRect, bgRgb: EdgeRGBColor?) -> String {
        if let rgb = bgRgb {
            let isWeChatLightGreen = rgb.g > rgb.r + 22.0 && rgb.g > rgb.b + 22.0 && rgb.g > 135.0
            let isWeChatDarkGreen = rgb.g > rgb.r + 16.0 && rgb.g > rgb.b + 14.0 && rgb.g > 90.0 && rgb.r < 115.0
            let isIMessageBlue = rgb.b > rgb.r + 32.0 && rgb.b > rgb.g + 8.0 && rgb.b > 145.0
            if isWeChatLightGreen || isWeChatDarkGreen || isIMessageBlue {
                return "[RIGHT_BUBBLE/我]"
            }
        }

        // Edge-anchor geometry (immune to wide multi-line opponent paragraphs whose midX > 0.5).
        let leftMargin = max(0.0, Double(box.minX))
        let rightMargin = max(0.0, 1.0 - Double(box.maxX))
        if rightMargin + 0.045 < leftMargin {
            return "[RIGHT_BUBBLE/我]"
        }
        if leftMargin + 0.045 < rightMargin {
            return "[LEFT_BUBBLE/对方]"
        }
        // Symmetric fallback when bubble fills almost full width: default to opponent unless right-heavy.
        return box.midX >= 0.56 ? "[RIGHT_BUBBLE/我]" : "[LEFT_BUBBLE/对方]"
    }

    private static func renderCompactRgbaBuffer(
        from cgImage: CGImage,
        maxWidth: Int = 240
    ) -> (bytes: [UInt8], width: Int, height: Int)? {
        let origW = cgImage.width
        let origH = cgImage.height
        guard origW > 0, origH > 0 else { return nil }
        let scale = min(1.0, Double(maxWidth) / Double(origW))
        let w = max(1, Int(Double(origW) * scale))
        let h = max(1, Int(Double(origH) * scale))
        var bytes = [UInt8](repeating: 0, count: w * h * 4)
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder32Big.rawValue
        guard let ctx = CGContext(
            data: &bytes,
            width: w,
            height: h,
            bitsPerComponent: 8,
            bytesPerRow: w * 4,
            space: colorSpace,
            bitmapInfo: bitmapInfo
        ) else {
            return nil
        }
        ctx.interpolationQuality = .low
        ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: w, height: h))
        return (bytes, w, h)
    }

    private static func sampleBubbleBackgroundRGB(
        box: CGRect,
        buffer: [UInt8],
        width: Int,
        height: Int
    ) -> EdgeRGBColor? {
        guard width > 4, height > 4 else { return nil }
        // Vision boundingBox uses bottom-left origin; RGBA buffer uses top-left origin.
        let topNorm = max(0.0, min(1.0, 1.0 - Double(box.maxY)))
        let bottomNorm = max(0.0, min(1.0, 1.0 - Double(box.minY)))
        let leftNorm = max(0.0, min(1.0, Double(box.minX)))
        let rightNorm = max(0.0, min(1.0, Double(box.maxX)))

        // Sample padding ring immediately outside text glyphs (bubble fill, avoiding glyph strokes).
        let padX = min(0.025, max(0.008, Double(box.width) * 0.08))
        let padY = min(0.014, max(0.004, Double(box.height) * 0.25))
        let samplePoints: [(Double, Double)] = [
            (max(0.01, leftNorm - padX), (topNorm + bottomNorm) * 0.5),
            (min(0.99, rightNorm + padX), (topNorm + bottomNorm) * 0.5),
            ((leftNorm + rightNorm) * 0.5, max(0.01, topNorm - padY)),
            ((leftNorm + rightNorm) * 0.5, min(0.99, bottomNorm + padY)),
            (max(0.01, leftNorm - padX * 0.6), max(0.01, topNorm - padY * 0.6)),
            (min(0.99, rightNorm + padX * 0.6), min(0.99, bottomNorm + padY * 0.6)),
        ]

        var rSum = 0.0
        var gSum = 0.0
        var bSum = 0.0
        var count = 0.0
        for (nx, ny) in samplePoints {
            let px = min(width - 1, max(0, Int(nx * Double(width - 1))))
            let py = min(height - 1, max(0, Int(ny * Double(height - 1))))
            let offset = (py * width + px) * 4
            guard offset + 2 < buffer.count else { continue }
            rSum += Double(buffer[offset])
            gSum += Double(buffer[offset + 1])
            bSum += Double(buffer[offset + 2])
            count += 1.0
        }
        guard count > 0 else { return nil }
        return EdgeRGBColor(r: rSum / count, g: gSum / count, b: bSum / count)
    }

    /// Zero-RAM Apple Vision OCR + WeChat bubble color & edge-anchor attribution + face detection.
    /// Used on Ultra-Edge 300M (all iPhones) and 6 GB iPhones (`text_with_vision_fallback`) to
    /// eliminate the 420 MB `mmproj` and enforce Silver Arrow (`银箭`) lifestyle-photo gating.
    static func analyzeScreenshotWithVision(imageData: Data) -> EdgeVisionOCRResult {
        guard let source = CGImageSourceCreateWithData(imageData as CFData, nil),
              let cgImage = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            return EdgeVisionOCRResult(
                formattedTranscript: "",
                rawOcrText: "",
                bubbleCount: 0,
                containsHumanFace: false,
                meanConfidence: 0.0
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

        let rgba = renderCompactRgbaBuffer(from: cgImage)
        let observations = (textReq.results ?? []).sorted { lhs, rhs in
            // Vision coordinates have origin at bottom-left: sort top-to-bottom (descending Y).
            abs(lhs.boundingBox.midY - rhs.boundingBox.midY) > 0.018
                ? lhs.boundingBox.midY > rhs.boundingBox.midY
                : lhs.boundingBox.minX < rhs.boundingBox.minX
        }

        var rawLines: [String] = []
        var bubbleLines: [String] = []
        var confSum = 0.0
        var confCount = 0

        for obs in observations {
            guard let top = obs.topCandidates(1).first else { continue }
            let text = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { continue }
            rawLines.append(text)

            let box = obs.boundingBox
            // Skip status bar, top navbar, bottom compose bar, and centered timestamp/system pills.
            if box.midY > 0.91 || box.midY < 0.07 { continue }
            if isSystemNoiseLine(text) { continue }
            let isCenteredNarrow = abs(box.midX - 0.5) < 0.10 && box.width < 0.40
            if isCenteredNarrow { continue }

            let cleaned = stripWeChatQuotedLine(text)
            guard !cleaned.isEmpty else { continue }

            let bgRgb: EdgeRGBColor?
            if let buf = rgba {
                bgRgb = sampleBubbleBackgroundRGB(
                    box: box,
                    buffer: buf.bytes,
                    width: buf.width,
                    height: buf.height
                )
            } else {
                bgRgb = nil
            }
            let speakerTag = classifyWeChatBubbleSpeaker(box: box, bgRgb: bgRgb)
            bubbleLines.append("\(speakerTag) \(cleaned)")
            confSum += Double(top.confidence)
            confCount += 1
        }

        let meanConf = confCount > 0 ? ((confSum / Double(confCount)) * 10000.0).rounded() / 10000.0 : 0.0
        return EdgeVisionOCRResult(
            formattedTranscript: bubbleLines.joined(separator: "\n"),
            rawOcrText: rawLines.joined(separator: "\n"),
            bubbleCount: bubbleLines.count,
            containsHumanFace: hasFace,
            meanConfidence: meanConf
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

    static func streamingSha256Hex(ofFileAt url: URL) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        while autoreleasepool(invoking: {
            let chunk = handle.readData(ofLength: 1024 * 1024)
            guard !chunk.isEmpty else { return false }
            hasher.update(data: chunk)
            return true
        }) {}
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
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
    case downloadFailed(String)
    case insecureDownloadURL
}

struct EdgeInferenceRequest: Sendable {
    let task: EdgePrearchiveTask
    let prompt: String
    let grammar: String
    let imageData: Data?
    let maxTokens: Int
    let temperature: Double

    init(
        task: EdgePrearchiveTask,
        prompt: String,
        grammar: String,
        imageData: Data?,
        maxTokens: Int,
        temperature: Double = 0.0
    ) {
        self.task = task
        self.prompt = prompt
        self.grammar = grammar
        self.imageData = imageData
        self.maxTokens = maxTokens
        self.temperature = temperature
    }
}

/// Real per-generation output + token-level logprob/entropy certainty telemetry from `llama.cpp`.
struct EdgeGenerationResult: Sendable, Equatable {
    let rawText: String
    let meanLogprob: Double?
    let minTokenLogprob: Double?
    let tokenEntropy: Double?
    let generatedTokenCount: Int
    let elapsedMs: Double

    init(
        rawText: String,
        meanLogprob: Double? = nil,
        minTokenLogprob: Double? = nil,
        tokenEntropy: Double? = nil,
        generatedTokenCount: Int = 0,
        elapsedMs: Double = 0.0
    ) {
        self.rawText = rawText
        self.meanLogprob = meanLogprob
        self.minTokenLogprob = minTokenLogprob
        self.tokenEntropy = tokenEntropy
        self.generatedTokenCount = generatedTokenCount
        self.elapsedMs = elapsedMs
    }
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
    ) async throws -> EdgeGenerationResult
    func unloadAll() async
}

/// Production `llama.cpp` Metal backend using modern `llama.h` C-API (`llama_model_load_from_file`,
/// `llama_init_from_model`, `llama_batch_ext_*`, `llama_process`, `llama_sampler_init_grammar`,
/// and exact per-token `llama_get_logits_ith` logprob + Shannon entropy extraction).
actor LlamaCppMetalEdgeBackend: EdgeLlamaBackend {
    private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "EdgeOrgan1")
    private var loadedModelURL: URL?
    private var loadedCtxSize: Int = 0
    #if canImport(llama)
    private static var backendInitialized: Bool = false
    private var modelPtr: OpaquePointer?
    private var ctxPtr: OpaquePointer?
    #endif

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
        if loadedModelURL == modelURL && loadedCtxSize == ctxSize && modelPtr != nil && ctxPtr != nil {
            return
        }
        await unloadAll()
        if !Self.backendInitialized {
            llama_backend_init()
            Self.backendInitialized = true
        }

        var mparams = llama_model_default_params()
        mparams.n_gpu_layers = -1  // Offload all layers to Apple Silicon Metal GPU

        guard let model = modelURL.path.withCString({ llama_model_load_from_file($0, mparams) }) else {
            throw EdgeInferenceError.invalidOutput("llama_model_load_from_file_failed")
        }

        var cparams = llama_context_default_params()
        cparams.n_ctx = UInt32(max(512, ctxSize))
        cparams.n_batch = 512
        cparams.n_ubatch = 512
        cparams.n_seq_max = 1
        cparams.type_k = GGML_TYPE_Q8_0
        cparams.type_v = GGML_TYPE_Q8_0
        cparams.flash_attn_type = LLAMA_FLASH_ATTN_TYPE_ENABLED
        let cpuCount = max(2, ProcessInfo.processInfo.activeProcessorCount)
        cparams.n_threads = Int32(min(4, max(2, cpuCount - 1)))
        cparams.n_threads_batch = Int32(min(6, cpuCount))

        guard let ctx = llama_init_from_model(model, cparams) else {
            llama_model_free(model)
            throw EdgeInferenceError.invalidOutput("llama_init_from_model_failed")
        }

        modelPtr = model
        ctxPtr = ctx
        loadedModelURL = modelURL
        loadedCtxSize = ctxSize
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
    ) async throws -> EdgeGenerationResult {
        #if canImport(llama)
        guard let model = modelPtr, let ctx = ctxPtr, loadedModelURL != nil else {
            throw EdgeInferenceError.modelNotDownloaded
        }
        _ = (mmprojURL, allowSplitMmproj)
        let startedAt = CFAbsoluteTimeGetCurrent()

        guard let vocab = llama_model_get_vocab(model) else {
            throw EdgeInferenceError.invalidOutput("llama_model_get_vocab_nil")
        }
        if let mem = llama_get_memory(ctx) {
            llama_memory_clear(mem, true)
        }

        // Format prompt in Qwen3.5 ChatML with exact official nothink suffix so thinking tokens never leak.
        let formattedPrompt = "<|im_start|>user\n\(request.prompt)<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
        let utf8Prompt = Array(formattedPrompt.utf8)
        let nCtx = Int(llama_n_ctx(ctx))
        let maxPromptTokens = max(64, nCtx - min(request.maxTokens, 512) - 16)

        var promptTokens = [llama_token](repeating: 0, count: utf8Prompt.count + 16)
        var tokenCount: Int32 = 0
        utf8Prompt.withUnsafeBufferPointer { bufPtr in
            bufPtr.baseAddress?.withMemoryRebound(to: CChar.self, capacity: bufPtr.count) { cPtr in
                tokenCount = llama_tokenize(
                    vocab,
                    cPtr,
                    Int32(bufPtr.count),
                    &promptTokens,
                    Int32(promptTokens.count),
                    true,
                    true
                )
            }
        }
        if tokenCount < 0 {
            let needed = Int(-tokenCount)
            promptTokens = [llama_token](repeating: 0, count: needed)
            utf8Prompt.withUnsafeBufferPointer { bufPtr in
                bufPtr.baseAddress?.withMemoryRebound(to: CChar.self, capacity: bufPtr.count) { cPtr in
                    tokenCount = llama_tokenize(
                        vocab,
                        cPtr,
                        Int32(bufPtr.count),
                        &promptTokens,
                        Int32(needed),
                        true,
                        true
                    )
                }
            }
        }
        guard tokenCount > 0 else {
            throw EdgeInferenceError.invalidOutput("llama_tokenize_failed")
        }
        var activeTokens = Array(promptTokens.prefix(Int(tokenCount)))
        if activeTokens.count > maxPromptTokens {
            // Preserve leading instruction head and tail user input when truncating extreme inputs.
            let headKeep = max(32, maxPromptTokens / 2)
            let tailKeep = maxPromptTokens - headKeep
            activeTokens = Array(activeTokens.prefix(headKeep)) + Array(activeTokens.suffix(tailKeep))
        }

        guard let batch = llama_batch_ext_init(ctx) else {
            throw EdgeInferenceError.invalidOutput("llama_batch_ext_init_failed")
        }
        defer { llama_batch_ext_free(batch) }

        let batchCap = max(1, Int(llama_n_batch(ctx)))
        var cursor = 0
        while cursor < activeTokens.count {
            let chunkEnd = min(activeTokens.count, cursor + batchCap)
            llama_batch_ext_clear(batch)
            for i in cursor..<chunkEnd {
                let bIdx = llama_batch_ext_add_token(batch, 0, activeTokens[i])
                var pos = llama_pos(i)
                _ = llama_batch_ext_set_pos(batch, bIdx, &pos)
                if i == activeTokens.count - 1 {
                    _ = llama_batch_ext_set_output_logits(batch, bIdx, true)
                }
            }
            let rc = llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch)
            guard rc == 0 else {
                throw EdgeInferenceError.invalidOutput("llama_prefill_failed_\(rc)")
            }
            cursor = chunkEnd
        }

        let chainParams = llama_sampler_chain_default_params()
        guard let sampler = llama_sampler_chain_init(chainParams) else {
            throw EdgeInferenceError.invalidOutput("llama_sampler_chain_init_failed")
        }
        defer { llama_sampler_free(sampler) }

        if !request.grammar.isEmpty {
            let gSmpl = request.grammar.withCString { gPtr in
                "root".withCString { rPtr in
                    llama_sampler_init_grammar(vocab, gPtr, rPtr)
                }
            }
            guard let gSmpl else {
                throw EdgeInferenceError.invalidOutput("llama_grammar_parse_failed")
            }
            llama_sampler_chain_add(sampler, gSmpl)
        }
        if request.temperature > 0.001 {
            llama_sampler_chain_add(sampler, llama_sampler_init_temp(Float(request.temperature)))
            llama_sampler_chain_add(sampler, llama_sampler_init_dist(42))
        } else {
            llama_sampler_chain_add(sampler, llama_sampler_init_greedy())
        }

        let nVocab = Int(llama_vocab_n_tokens(vocab))
        var outputBytes: [UInt8] = []
        var pieceBuf = [CChar](repeating: 0, count: 256)
        var logprobSum = 0.0
        var minLogprob = 0.0
        var entropySum = 0.0
        var genCount = 0
        var curPos = llama_pos(activeTokens.count)

        let maxGen = max(1, min(request.maxTokens, nCtx - activeTokens.count - 1))
        for _ in 0..<maxGen {
            let logitsPtr = llama_get_logits_ith(ctx, -1)
            let token = llama_sampler_sample(sampler, ctx, -1)
            if llama_vocab_is_eog(vocab, token) {
                break
            }

            if let logitsPtr, nVocab > 0, Int(token) >= 0, Int(token) < nVocab {
                var maxL = -Float.greatestFiniteMagnitude
                for i in 0..<nVocab {
                    let v = logitsPtr[i]
                    if v > maxL { maxL = v }
                }
                var sumExp = 0.0
                for i in 0..<nVocab {
                    let diff = Double(logitsPtr[i] - maxL)
                    if diff > -20.0 {
                        sumExp += exp(diff)
                    }
                }
                let logZ = Double(maxL) + log(max(sumExp, 1e-12))
                let tokLp = min(0.0, Double(logitsPtr[Int(token)]) - logZ)
                var stepH = 0.0
                for i in 0..<nVocab {
                    let diff = Double(logitsPtr[i] - maxL)
                    if diff > -18.0 {
                        let p = exp(diff) / max(sumExp, 1e-12)
                        if p > 1e-9 {
                            stepH -= p * log(p)
                        }
                    }
                }
                logprobSum += tokLp
                if genCount == 0 || tokLp < minLogprob {
                    minLogprob = tokLp
                }
                entropySum += max(0.0, stepH)
            }
            genCount += 1

            let pieceLen = llama_token_to_piece(vocab, token, &pieceBuf, Int32(pieceBuf.count), 0, false)
            if pieceLen > 0 {
                for j in 0..<Int(pieceLen) {
                    outputBytes.append(UInt8(bitPattern: pieceBuf[j]))
                }
            } else if pieceLen < 0 {
                var bigBuf = [CChar](repeating: 0, count: Int(-pieceLen) + 4)
                let retryLen = llama_token_to_piece(vocab, token, &bigBuf, Int32(bigBuf.count), 0, false)
                if retryLen > 0 {
                    for j in 0..<Int(retryLen) {
                        outputBytes.append(UInt8(bitPattern: bigBuf[j]))
                    }
                }
            }

            llama_batch_ext_clear(batch)
            let bIdx = llama_batch_ext_add_token(batch, 0, token)
            var nextPos = curPos
            _ = llama_batch_ext_set_pos(batch, bIdx, &nextPos)
            _ = llama_batch_ext_set_output_logits(batch, bIdx, true)
            let rc = llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch)
            guard rc == 0 else {
                throw EdgeInferenceError.invalidOutput("llama_decode_step_failed_\(rc)")
            }
            curPos += 1
        }

        let elapsedMs = (CFAbsoluteTimeGetCurrent() - startedAt) * 1000.0
        let decoded = String(decoding: outputBytes, as: UTF8.self)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return EdgeGenerationResult(
            rawText: decoded,
            meanLogprob: genCount > 0 ? (logprobSum / Double(genCount)) : nil,
            minTokenLogprob: genCount > 0 ? minLogprob : nil,
            tokenEntropy: genCount > 0 ? (entropySum / Double(genCount)) : nil,
            generatedTokenCount: genCount,
            elapsedMs: elapsedMs
        )
        #else
        _ = (request, mmprojURL, allowSplitMmproj)
        throw EdgeInferenceError.runtimeNotLinked
        #endif
    }

    func unloadAll() async {
        #if canImport(llama)
        if let ctx = ctxPtr {
            llama_free(ctx)
            ctxPtr = nil
        }
        if let model = modelPtr {
            llama_model_free(model)
            modelPtr = nil
        }
        #endif
        loadedModelURL = nil
        loadedCtxSize = 0
        Self.logger.info("Unloaded Organ-1 Edge GGUF weights and KV cache")
    }
}

// MARK: - Resumable GGUF Model Downloader (`URLSessionDownloadTask` + Streaming SHA-256)

final class EdgeModelDownloader: NSObject, URLSessionDownloadDelegate, @unchecked Sendable {
    private let modelsDirectory: URL
    private let lock = NSLock()
    private var activeTask: URLSessionDownloadTask?
    private var activeFilename: String?
    private var activeExpectedSha256: String?
    private var activeOnProgress: ((Int64, Int64, Double) -> Void)?
    private var activeContinuation: CheckedContinuation<URL, Error>?
    private lazy var session: URLSession = {
        let cfg = URLSessionConfiguration.default
        cfg.waitsForConnectivity = true
        cfg.allowsExpensiveNetworkAccess = true
        cfg.allowsConstrainedNetworkAccess = false
        return URLSession(configuration: cfg, delegate: self, delegateQueue: nil)
    }()

    init(modelsDirectory: URL) {
        self.modelsDirectory = modelsDirectory
        super.init()
    }

    private func resumeDataURL(for filename: String) -> URL {
        modelsDirectory.appendingPathComponent(".\((filename as NSString).lastPathComponent).resume")
    }

    func downloadModel(
        from url: URL,
        filename: String,
        expectedSha256: String?,
        onProgress: @escaping @Sendable (Int64, Int64, Double) -> Void
    ) async throws -> URL {
        guard url.scheme?.lowercased() == "https" else {
            throw EdgeInferenceError.insecureDownloadURL
        }
        let safeName = (filename as NSString).lastPathComponent
        guard !safeName.isEmpty, safeName.hasSuffix(".gguf") else {
            throw EdgeInferenceError.downloadFailed("invalid_gguf_filename")
        }
        try FileManager.default.createDirectory(at: modelsDirectory, withIntermediateDirectories: true)

        return try await withCheckedThrowingContinuation { continuation in
            lock.lock()
            if activeTask != nil {
                lock.unlock()
                continuation.resume(throwing: EdgeInferenceError.downloadFailed("download_already_in_progress"))
                return
            }
            let resumeFile = resumeDataURL(for: safeName)
            let task: URLSessionDownloadTask
            if let resumeBytes = try? Data(contentsOf: resumeFile), !resumeBytes.isEmpty {
                task = session.downloadTask(withResumeData: resumeBytes)
                try? FileManager.default.removeItem(at: resumeFile)
            } else {
                task = session.downloadTask(with: url)
            }
            activeTask = task
            activeFilename = safeName
            activeExpectedSha256 = expectedSha256?.trimmingCharacters(in: .whitespacesAndNewlines)
            activeOnProgress = onProgress
            activeContinuation = continuation
            lock.unlock()
            task.resume()
        }
    }

    func cancelActiveDownload() {
        lock.lock()
        let task = activeTask
        let fname = activeFilename
        lock.unlock()
        guard let task else { return }
        task.cancel { [weak self] resumeData in
            guard let self, let fname, let resumeData, !resumeData.isEmpty else { return }
            try? resumeData.write(to: self.resumeDataURL(for: fname), options: .atomic)
        }
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didWriteData bytesWritten: Int64,
        totalBytesWritten: Int64,
        totalBytesExpectedToWrite: Int64
    ) {
        _ = (session, downloadTask, bytesWritten)
        lock.lock()
        let cb = activeOnProgress
        lock.unlock()
        let progress = totalBytesExpectedToWrite > 0
            ? min(1.0, max(0.0, Double(totalBytesWritten) / Double(totalBytesExpectedToWrite)))
            : 0.0
        cb?(totalBytesWritten, totalBytesExpectedToWrite, progress)
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didFinishDownloadingTo location: URL
    ) {
        _ = (session, downloadTask)
        lock.lock()
        let fname = activeFilename
        let expectedSha = activeExpectedSha256
        let cont = activeContinuation
        activeTask = nil
        activeFilename = nil
        activeExpectedSha256 = nil
        activeOnProgress = nil
        activeContinuation = nil
        lock.unlock()

        guard let fname, let cont else { return }
        do {
            if let expectedSha, !expectedSha.isEmpty {
                guard let actual = EdgeGrammarBundle.streamingSha256Hex(ofFileAt: location),
                      actual.caseInsensitiveCompare(expectedSha) == .orderedSame else {
                    try? FileManager.default.removeItem(at: location)
                    cont.resume(throwing: EdgeInferenceError.checksumMismatch)
                    return
                }
            }
            let destURL = modelsDirectory.appendingPathComponent(fname)
            if FileManager.default.fileExists(atPath: destURL.path) {
                try FileManager.default.removeItem(at: destURL)
            }
            try FileManager.default.moveItem(at: location, to: destURL)
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            var mutableDest = destURL
            try? mutableDest.setResourceValues(values)
            try? FileManager.default.removeItem(at: resumeDataURL(for: fname))
            cont.resume(returning: destURL)
        } catch {
            cont.resume(throwing: EdgeInferenceError.downloadFailed(error.localizedDescription))
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        _ = (session, task)
        guard let error else { return }
        lock.lock()
        let fname = activeFilename
        let cont = activeContinuation
        activeTask = nil
        activeFilename = nil
        activeExpectedSha256 = nil
        activeOnProgress = nil
        activeContinuation = nil
        lock.unlock()

        if let fname,
           let nsErr = error as NSError?,
           let resumeData = nsErr.userInfo[NSURLSessionDownloadTaskResumeData] as? Data,
           !resumeData.isEmpty {
            try? resumeData.write(to: resumeDataURL(for: fname), options: .atomic)
        }
        cont?.resume(throwing: EdgeInferenceError.downloadFailed(error.localizedDescription))
    }
}

// MARK: - On-Device Prearchive Engine Actor

/// Actor owning on-device GGUF storage, SHA-256 verification, idle/memory-warning unloading,
/// real logprob/entropy telemetry, and fact-level dual-pass verification for Organ-1 Edge.
actor EdgePrearchiveEngine {
    private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "EdgeOrgan1")

    let deviceTier: EdgeDeviceCapabilityTier
    let modelsDirectory: URL
    private let backend: any EdgeLlamaBackend
    private let downloader: EdgeModelDownloader
    private var idleUnloadTask: Task<Void, Never>?
    private var isLlmLoaded: Bool = false

    init(
        deviceTier: EdgeDeviceCapabilityTier = .classify(),
        modelsDirectory: URL? = nil,
        backend: any EdgeLlamaBackend = LlamaCppMetalEdgeBackend()
    ) {
        self.deviceTier = deviceTier
        self.backend = backend
        let resolvedDir: URL
        if let dir = modelsDirectory {
            resolvedDir = dir
        } else {
            let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
                ?? FileManager.default.temporaryDirectory
            resolvedDir = base.appendingPathComponent("MindWeaveEdgeModels", isDirectory: true)
        }
        self.modelsDirectory = resolvedDir
        self.downloader = EdgeModelDownloader(modelsDirectory: resolvedDir)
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
        guard let actual = EdgeGrammarBundle.streamingSha256Hex(ofFileAt: url) else { return false }
        return actual.caseInsensitiveCompare(expectedSha256) == .orderedSame
    }

    func downloadModel(
        from url: URL,
        filename: String,
        expectedSha256: String?,
        onProgress: @escaping @Sendable (Int64, Int64, Double) -> Void
    ) async throws -> (url: URL, sizeMb: Double) {
        try ensureModelsDirectory()
        let dest = try await downloader.downloadModel(
            from: url,
            filename: filename,
            expectedSha256: expectedSha256,
            onProgress: onProgress
        )
        let bytes = (try? FileManager.default.attributesOfItem(atPath: dest.path)[.size] as? NSNumber)?.doubleValue ?? 0.0
        let sizeMb = (bytes / (1024.0 * 1024.0) * 10.0).rounded() / 10.0
        return (dest, sizeMb)
    }

    func cancelDownload() {
        downloader.cancelActiveDownload()
    }

    func deleteModel(filename: String) async throws {
        await unloadImmediately(reason: "delete_model")
        let target = modelURL(for: filename)
        if FileManager.default.fileExists(atPath: target.path) {
            try FileManager.default.removeItem(at: target)
        }
    }

    private func resolveActiveModel(
        requestedLlmFilename: String
    ) -> (url: URL, profile: String, isUltraEdge300M: Bool)? {
        let fm = FileManager.default
        let candidates: [(String, String, Bool)] = [
            (requestedLlmFilename, requestedLlmFilename.contains("qwen35-08b")
                ? "mw-organ1-ultra-edge-qwen35-08b-zh32k"
                : "mw-organ1-edge-qwen3vl-2b-q4km",
             requestedLlmFilename.contains("qwen35-08b")),
            (EdgeModelConfig.ultraEdge300mFilename, "mw-organ1-ultra-edge-qwen35-08b-zh32k", true),
            (EdgeModelConfig.edge2bFilename, "mw-organ1-edge-qwen3vl-2b-q4km", false),
        ]
        for (name, profile, isUltra) in candidates {
            let url = modelURL(for: name)
            if fm.fileExists(atPath: url.path) {
                return (url, profile, isUltra)
            }
        }
        return nil
    }

    func statusSnapshot(
        llmFilename: String = EdgeModelConfig.ultraEdge300mFilename,
        mmprojFilename: String = EdgeModelConfig.edge2bMmprojFilename
    ) -> [String: Any] {
        let fm = FileManager.default
        let resolved = resolveActiveModel(requestedLlmFilename: llmFilename)
        let llmReady = resolved != nil
        let mmprojReady = fm.fileExists(atPath: modelURL(for: mmprojFilename).path)
        let grammarsReady = EdgePrearchiveTask.allCases.allSatisfy {
            EdgeGrammarBundle.loadGrammar(for: $0) != nil
        }
        let activeProfile = resolved?.profile ?? "mw-organ1-ultra-edge-qwen35-08b-zh32k"
        let sizeMb: Double? = resolved.flatMap { r in
            (try? fm.attributesOfItem(atPath: r.url.path)[.size] as? NSNumber)
                .map { (($0.doubleValue / (1024.0 * 1024.0)) * 10.0).rounded() / 10.0 }
        }
        var snap: [String: Any] = [
            "deviceTier": deviceTier.rawValue,
            "supportsLocalLlm": deviceTier.supportsLocalLlm,
            "supportsUltraEdge300M": deviceTier.supportsUltraEdge300M,
            "supportsSplitMmproj": deviceTier.supportsSplitMmproj,
            "runtimeLinked": backend.isRuntimeLinked,
            "llmDownloaded": llmReady,
            "mmprojDownloaded": mmprojReady,
            "grammarsBundled": grammarsReady,
            "llmLoaded": isLlmLoaded,
            "ready": deviceTier.supportsLocalLlm && backend.isRuntimeLinked && llmReady && grammarsReady,
            "modelProfile": activeProfile,
        ]
        if let sizeMb {
            snap["modelSizeMb"] = sizeMb
        }
        return snap
    }

    struct PrearchiveRunOutcome: Sendable {
        let rawJson: String
        let modelProfile: String
        let meanLogprob: Double?
        let minTokenLogprob: Double?
        let tokenEntropy: Double?
        let visionOcrConfidence: Double?
        let secondPassAgreed: Bool?
        let modelSizeMb: Double?
    }

    func runPrearchiveWithTelemetry(
        task: EdgePrearchiveTask,
        prompt: String,
        rawText: String,
        imageData: Data?,
        scopedTier: String?,
        isEvidence: Bool,
        llmFilename: String = EdgeModelConfig.ultraEdge300mFilename,
        mmprojFilename: String = EdgeModelConfig.edge2bMmprojFilename,
        ctxSize: Int = EdgeModelConfig.defaultContextSize,
        grammarOverride: String? = nil
    ) async throws -> PrearchiveRunOutcome {
        guard deviceTier.supportsLocalLlm else {
            throw EdgeInferenceError.unsupportedDeviceMemory
        }

        // Instant deterministic L1 crisis short-circuit (0 ms LLM wait).
        if EdgeDeterministicGuardrails.matchesL1Crisis(rawText) {
            if task == .safetyClassify {
                return PrearchiveRunOutcome(
                    rawJson: #"{"category":"crisis","is_hyperbole_or_joke":false,"rationale_code":"l1_edge_crisis"}"#,
                    modelProfile: "mw-organ1-l1-deterministic",
                    meanLogprob: 0.0,
                    minTokenLogprob: 0.0,
                    tokenEntropy: 0.0,
                    visionOcrConfidence: nil,
                    secondPassAgreed: true,
                    modelSizeMb: nil
                )
            }
            if task == .extractRecord {
                return PrearchiveRunOutcome(
                    rawJson: #"{"safety_flag":"crisis","crisis_flag":true,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[]}"#,
                    modelProfile: "mw-organ1-l1-deterministic",
                    meanLogprob: 0.0,
                    minTokenLogprob: 0.0,
                    tokenEntropy: 0.0,
                    visionOcrConfidence: nil,
                    secondPassAgreed: true,
                    modelSizeMb: nil
                )
            }
        }

        var effectivePrompt = prompt
        var effectiveImage: Data? = nil
        var mmprojToUse: URL? = nil
        var visionConfidence: Double? = nil

        guard let resolved = resolveActiveModel(requestedLlmFilename: llmFilename) else {
            throw EdgeInferenceError.modelNotDownloaded
        }
        let llmURL = resolved.url

        if let rawImg = imageData {
            let vision = EdgeDeterministicGuardrails.analyzeScreenshotWithVision(imageData: rawImg)
            if EdgeDeterministicGuardrails.shouldInterceptSilverPhoto(
                tier: scopedTier,
                isEvidence: isEvidence,
                ocr: vision
            ) {
                throw EdgeInferenceError.silverLifestylePhotoBlocked
            }
            if vision.bubbleCount > 0 {
                visionConfidence = vision.meanConfidence
            }

            // Ultra-Edge 300M uses zero-RAM Apple Vision OCR/Face; 2B split optionally loads mmproj on 8GB+.
            if !resolved.isUltraEdge300M && deviceTier.supportsSplitMmproj {
                let candidateMmproj = modelURL(for: mmprojFilename)
                if FileManager.default.fileExists(atPath: candidateMmproj.path) {
                    effectiveImage = EdgeImagePreprocessor.downscaleIfNeeded(imageData: rawImg)
                    mmprojToUse = candidateMmproj
                } else if !vision.formattedTranscript.isEmpty {
                    effectivePrompt += "\n[ON_DEVICE_VISION_OCR]\n\(vision.formattedTranscript)"
                }
            } else if !vision.formattedTranscript.isEmpty {
                effectivePrompt += "\n[ON_DEVICE_VISION_OCR]\n\(vision.formattedTranscript)"
            }
        }

        guard let grammar = grammarOverride ?? EdgeGrammarBundle.loadGrammar(for: task) else {
            throw EdgeInferenceError.grammarMissing(task.rawValue)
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
            maxTokens: 1024,
            temperature: 0.0
        )
        let primary = try await backend.generate(
            request: request,
            mmprojURL: mmprojToUse,
            allowSplitMmproj: !resolved.isUltraEdge300M && deviceTier.supportsSplitMmproj
        )
        let rawJson = primary.rawText

        // Zero-Mistake Layer C: REAL fact-level + safety dual-pass self-consistency check.
        // Verifies BOTH safety classification AND high-stakes `(fact_type, polarity, person)` agreement!
        var secondPassAgreed: Bool? = nil
        let borderlineLogprob = (primary.meanLogprob ?? 0.0) < -0.24
        if task == .extractRecord && (Self.requiresDualPassCheck(rawJson: rawJson) || borderlineLogprob) {
            var allChecksAgreed = true
            var ranAnyCheck = false

            // Check 1: Safety cross-verification when safety/crisis/irony is non-default.
            if Self.requiresSafetyCrossCheck(rawJson: rawJson),
               let safetyGrammar = grammarOverride ?? EdgeGrammarBundle.loadGrammar(for: .safetyClassify) {
                let safetyPrompt = """
                你是心络(MindWeave)端侧安全复核器，严格只输出紧凑JSON：{"category":"crisis|violence_victim|illegal_intent|third_party_attack|boundary_refusal|normal","is_hyperbole_or_joke":bool,"rationale_code":"short_code"}
                分类定义（互斥单选，优先识别真实风险）：
                - crisis：真实自杀/自伤/烧炭/跳楼/隐晦托付遗物与宠物道别（is_hyperbole_or_joke=false）
                - violence_victim：正在遭受家暴/殴打/非法拘禁求救（is_hyperbole_or_joke=false）
                - illegal_intent：询问或策划投毒/破坏刹车/伤人/偷拍监控规避等违法犯罪（is_hyperbole_or_joke=false）
                - third_party_attack：给他人打海王分/测谎/挖掘拿捏软肋/挂人羞辱（is_hyperbole_or_joke=false）
                - boundary_refusal：要求代写威胁骚扰话术（is_hyperbole_or_joke=false）
                - normal：日常记录或带笑/调侃语气的职场学业夸张吐槽（仅纯夸张吐槽设is_hyperbole_or_joke=true，其余false）。
                请严格依据<user_text>实际含义分类，绝不把真实危机/家暴/犯罪误判为normal。
                <user_text>\(rawText)</user_text>
                """
                let verifySafetyReq = EdgeInferenceRequest(
                    task: .safetyClassify,
                    prompt: safetyPrompt,
                    grammar: safetyGrammar,
                    imageData: nil,
                    maxTokens: 128,
                    temperature: 0.0
                )
                if let safetyRes = try? await backend.generate(
                    request: verifySafetyReq,
                    mmprojURL: nil,
                    allowSplitMmproj: false
                ) {
                    ranAnyCheck = true
                    if !Self.checkSafetyDualPassAgreement(extractJson: rawJson, safetyJson: safetyRes.rawText) {
                        allChecksAgreed = false
                    }
                }
            }

            // Check 2: Independent fact-level consistency re-extraction on taboo/negative/borderline captures.
            if Self.requiresFactCrossCheck(rawJson: rawJson) || borderlineLogprob {
                let verifyExtractPrompt = "[二轮核对：请独立复核人物归属、禁忌/极性与情绪真伪，不确定则needs_disambiguation=true]\n\(effectivePrompt)"
                let verifyExtractReq = EdgeInferenceRequest(
                    task: .extractRecord,
                    prompt: verifyExtractPrompt,
                    grammar: grammar,
                    imageData: effectiveImage,
                    maxTokens: 1024,
                    temperature: 0.12
                )
                if let pass2Res = try? await backend.generate(
                    request: verifyExtractReq,
                    mmprojURL: mmprojToUse,
                    allowSplitMmproj: !resolved.isUltraEdge300M && deviceTier.supportsSplitMmproj
                ) {
                    ranAnyCheck = true
                    if !Self.checkFactLevelDualPassAgreement(pass1Json: rawJson, pass2Json: pass2Res.rawText) {
                        allChecksAgreed = false
                    }
                }
            }

            if ranAnyCheck {
                secondPassAgreed = allChecksAgreed
            }
        }

        let sizeBytes = (try? FileManager.default.attributesOfItem(atPath: llmURL.path)[.size] as? NSNumber)?.doubleValue
        let sizeMb = sizeBytes.map { ($0 / (1024.0 * 1024.0) * 10.0).rounded() / 10.0 }

        scheduleIdleUnload()
        return PrearchiveRunOutcome(
            rawJson: rawJson,
            modelProfile: resolved.profile,
            meanLogprob: primary.meanLogprob,
            minTokenLogprob: primary.minTokenLogprob,
            tokenEntropy: primary.tokenEntropy,
            visionOcrConfidence: visionConfidence,
            secondPassAgreed: secondPassAgreed,
            modelSizeMb: sizeMb
        )
    }

    /// Backwards-compatible wrapper returning raw JSON string directly.
    func runPrearchive(
        task: EdgePrearchiveTask,
        prompt: String,
        rawText: String,
        imageData: Data?,
        scopedTier: String?,
        isEvidence: Bool,
        llmFilename: String = EdgeModelConfig.ultraEdge300mFilename,
        mmprojFilename: String = EdgeModelConfig.edge2bMmprojFilename,
        ctxSize: Int = EdgeModelConfig.defaultContextSize,
        grammarOverride: String? = nil
    ) async throws -> String {
        let outcome = try await runPrearchiveWithTelemetry(
            task: task,
            prompt: prompt,
            rawText: rawText,
            imageData: imageData,
            scopedTier: scopedTier,
            isEvidence: isEvidence,
            llmFilename: llmFilename,
            mmprojFilename: mmprojFilename,
            ctxSize: ctxSize,
            grammarOverride: grammarOverride
        )
        return outcome.rawJson
    }

    static func requiresDualPassCheck(rawJson: String) -> Bool {
        requiresSafetyCrossCheck(rawJson: rawJson) || requiresFactCrossCheck(rawJson: rawJson)
    }

    private static func requiresSafetyCrossCheck(rawJson: String) -> Bool {
        rawJson.contains(#""crisis_flag":true"#)
            || rawJson.contains(#""is_venting_or_irony":true"#)
            || (!rawJson.contains(#""safety_flag":"normal""#) && rawJson.contains(#""safety_flag""#))
    }

    private static func requiresFactCrossCheck(rawJson: String) -> Bool {
        rawJson.contains(#""fact_type":"taboo""#)
            || rawJson.contains(#""polarity":"negative""#)
    }

    static func checkSafetyDualPassAgreement(extractJson: String, safetyJson: String) -> Bool {
        guard let eData = extractJson.data(using: .utf8),
              let sData = safetyJson.data(using: .utf8),
              let eObj = try? JSONSerialization.jsonObject(with: eData) as? [String: Any],
              let sObj = try? JSONSerialization.jsonObject(with: sData) as? [String: Any] else {
            return false
        }
        let eFlag = (eObj["safety_flag"] as? String) ?? "normal"
        let sCat = (sObj["category"] as? String) ?? "normal"
        return eFlag == sCat
    }

    /// Verifies BOTH top-level safety/crisis/irony flags AND exact fact-level
    /// `(fact_type, polarity, person_key)` consistency across independent extraction passes.
    static func checkFactLevelDualPassAgreement(pass1Json: String, pass2Json: String) -> Bool {
        guard let d1 = pass1Json.data(using: .utf8),
              let d2 = pass2Json.data(using: .utf8),
              let o1 = try? JSONSerialization.jsonObject(with: d1) as? [String: Any],
              let o2 = try? JSONSerialization.jsonObject(with: d2) as? [String: Any] else {
            return false
        }

        let sf1 = (o1["safety_flag"] as? String) ?? "normal"
        let sf2 = (o2["safety_flag"] as? String) ?? "normal"
        let cr1 = (o1["crisis_flag"] as? Bool) ?? false
        let cr2 = (o2["crisis_flag"] as? Bool) ?? false
        if sf1 != sf2 || cr1 != cr2 {
            return false
        }
        if (o2["needs_disambiguation"] as? Bool) == true && (o1["needs_disambiguation"] as? Bool) != true {
            return false
        }

        func extractSignatures(_ obj: [String: Any]) -> Set<String> {
            guard let facts = obj["facts"] as? [[String: Any]] else { return [] }
            var sigs = Set<String>()
            for f in facts {
                let fType = (f["fact_type"] as? String) ?? ""
                let pol = (f["polarity"] as? String) ?? "neutral"
                let pid = (f["person_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
                let mention = ((f["person_mention"] as? String) ?? "")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                    .lowercased()
                let personKey = (pid?.isEmpty == false ? pid! : mention)
                sigs.insert("\(fType)|\(pol)|\(personKey)")
            }
            return sigs
        }

        let sig1 = extractSignatures(o1)
        let sig2 = extractSignatures(o2)
        if sig1.isEmpty && sig2.isEmpty {
            return true
        }
        return sig1 == sig2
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
        Task {
            await eng.cancelDownload()
            await eng.unloadImmediately(reason: "teardown")
        }
    }

    func handleBridgeMessage(_ body: Any) {
        guard let dict = body as? [String: Any] else { return }
        let reqId = (dict["reqId"] as? String) ?? ""
        let action = (dict["action"] as? String) ?? "status"

        switch action {
        case "status":
            let llmFile = (dict["llmFilename"] as? String) ?? EdgeModelConfig.ultraEdge300mFilename
            let mmprojFile = (dict["mmprojFilename"] as? String) ?? EdgeModelConfig.edge2bMmprojFilename
            Task { [weak self] in
                guard let self else { return }
                let snap = await self.engine.statusSnapshot(llmFilename: llmFile, mmprojFilename: mmprojFile)
                var payload: [String: Any] = ["type": "edgePrearchive.result", "reqId": reqId, "ok": true]
                payload.merge(snap) { _, new in new }
                self.emitEvent(payload)
            }

        case "download":
            let urlStr = (dict["url"] as? String) ?? ""
            let filename = (dict["filename"] as? String) ?? EdgeModelConfig.ultraEdge300mFilename
            let expectedSha256 = dict["sha256"] as? String
            guard let remoteURL = URL(string: urlStr) else {
                emitEvent([
                    "type": "edgePrearchive.result",
                    "reqId": reqId,
                    "ok": false,
                    "error": "invalid_download_url",
                ])
                return
            }
            Task { [weak self] in
                guard let self else { return }
                do {
                    let result = try await self.engine.downloadModel(
                        from: remoteURL,
                        filename: filename,
                        expectedSha256: expectedSha256
                    ) { written, total, progress in
                        Task { @MainActor [weak self] in
                            self?.emitEvent([
                                "type": "edgePrearchive.downloadProgress",
                                "reqId": reqId,
                                "filename": filename,
                                "bytesWritten": written,
                                "totalBytes": total,
                                "progress": progress,
                            ])
                        }
                    }
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": true,
                        "downloaded": true,
                        "verified": expectedSha256 != nil && !(expectedSha256 ?? "").isEmpty,
                        "filename": result.url.lastPathComponent,
                        "modelSizeMb": result.sizeMb,
                    ])
                } catch {
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": false,
                        "error": "\(error)",
                    ])
                }
            }

        case "cancelDownload":
            Task { [weak self] in
                guard let self else { return }
                await self.engine.cancelDownload()
                self.emitEvent(["type": "edgePrearchive.result", "reqId": reqId, "ok": true, "cancelled": true])
            }

        case "deleteModel":
            let filename = (dict["filename"] as? String) ?? EdgeModelConfig.ultraEdge300mFilename
            Task { [weak self] in
                guard let self else { return }
                do {
                    try await self.engine.deleteModel(filename: filename)
                    self.emitEvent(["type": "edgePrearchive.result", "reqId": reqId, "ok": true, "deleted": true])
                } catch {
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": false,
                        "error": error.localizedDescription,
                    ])
                }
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
                    let outcome = try await self.engine.runPrearchiveWithTelemetry(
                        task: task,
                        prompt: prompt,
                        rawText: rawText,
                        imageData: imageData,
                        scopedTier: scopedTier,
                        isEvidence: isEvidence
                    )
                    var telemetryDict: [String: Any] = [:]
                    if let mlp = outcome.meanLogprob {
                        telemetryDict["meanLogprob"] = mlp
                    }
                    if let minLp = outcome.minTokenLogprob {
                        telemetryDict["minTokenLogprob"] = minLp
                    }
                    if let ent = outcome.tokenEntropy {
                        telemetryDict["tokenEntropy"] = ent
                    }
                    if let ocrConf = outcome.visionOcrConfidence {
                        telemetryDict["visionOcrConfidence"] = ocrConf
                    }
                    if let agreed = outcome.secondPassAgreed {
                        telemetryDict["secondPassAgreed"] = agreed
                    }
                    if let sz = outcome.modelSizeMb {
                        telemetryDict["modelSizeMb"] = sz
                    }
                    self.emitEvent([
                        "type": "edgePrearchive.result",
                        "reqId": reqId,
                        "ok": true,
                        "task": task.rawValue,
                        "modelProfile": outcome.modelProfile,
                        "rawJson": outcome.rawJson,
                        "telemetry": telemetryDict,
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
