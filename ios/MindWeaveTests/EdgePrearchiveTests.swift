import Foundation
import XCTest
@testable import MindWeave

private actor MockEdgeLlamaBackend: EdgeLlamaBackend {
    nonisolated let isRuntimeLinked: Bool = true
    private(set) var loadCount: Int = 0
    private(set) var unloadCount: Int = 0
    private(set) var generateCallCount: Int = 0
    private(set) var lastMmprojUsed: URL?
    private(set) var lastGrammar: String = ""
    let responses: [EdgeGenerationResult]

    init(cannedOutput: String, meanLogprob: Double? = -0.10, minTokenLogprob: Double? = -0.40, tokenEntropy: Double? = 0.18) {
        self.responses = [
            EdgeGenerationResult(
                rawText: cannedOutput,
                meanLogprob: meanLogprob,
                minTokenLogprob: minTokenLogprob,
                tokenEntropy: tokenEntropy,
                generatedTokenCount: 24,
                elapsedMs: 42.0
            ),
        ]
    }

    init(responses: [EdgeGenerationResult]) {
        self.responses = responses
    }

    func loadLlm(at modelURL: URL, ctxSize: Int) async throws {
        _ = (modelURL, ctxSize)
        loadCount += 1
    }

    func generate(
        request: EdgeInferenceRequest,
        mmprojURL: URL?,
        allowSplitMmproj: Bool
    ) async throws -> EdgeGenerationResult {
        _ = allowSplitMmproj
        lastMmprojUsed = mmprojURL
        lastGrammar = request.grammar
        let idx = min(generateCallCount, max(0, responses.count - 1))
        generateCallCount += 1
        return responses[idx]
    }

    func unloadAll() async {
        unloadCount += 1
    }
}

final class EdgePrearchiveTests: XCTestCase {
    func testDeviceTierClassificationMatchesIphoneMemoryEnvelopes() {
        XCTAssertEqual(EdgeDeviceCapabilityTier.classify(physicalMemoryBytes: 3_000_000_000), .cloudFallbackOnly)
        XCTAssertEqual(EdgeDeviceCapabilityTier.classify(physicalMemoryBytes: 4_000_000_000), .ultraEdgeOnly4GB)
        XCTAssertEqual(EdgeDeviceCapabilityTier.classify(physicalMemoryBytes: 6_000_000_000), .textWithVisionFallback)
        XCTAssertEqual(EdgeDeviceCapabilityTier.classify(physicalMemoryBytes: 8_000_000_000), .fullMultimodal)
        XCTAssertTrue(EdgeDeviceCapabilityTier.fullMultimodal.supportsSplitMmproj)
        XCTAssertFalse(EdgeDeviceCapabilityTier.textWithVisionFallback.supportsSplitMmproj)
        XCTAssertTrue(EdgeDeviceCapabilityTier.ultraEdgeOnly4GB.supportsUltraEdge300M)
        XCTAssertFalse(EdgeDeviceCapabilityTier.ultraEdgeOnly4GB.supportsSplitMmproj)
        XCTAssertTrue(EdgeDeviceCapabilityTier.textWithVisionFallback.supportsLocalLlm)
        XCTAssertFalse(EdgeDeviceCapabilityTier.cloudFallbackOnly.supportsLocalLlm)
    }

    func testWeChatColorAndAnchorBubbleClassifierHandlesLongOpponentAndGreenSelfBubbles() {
        // Long multi-line opponent bubble anchored at left avatar (minX=0.14, width=0.68 -> midX=0.48)
        let longLeft = CGRect(x: 0.14, y: 0.40, width: 0.68, height: 0.12)
        let whiteBg = EdgeRGBColor(r: 252, g: 252, b: 252)
        XCTAssertEqual(
            EdgeDeterministicGuardrails.classifyWeChatBubbleSpeaker(box: longLeft, bgRgb: whiteBg),
            "[LEFT_BUBBLE/对方]"
        )

        // Short opponent bubble with white background
        let shortLeft = CGRect(x: 0.15, y: 0.55, width: 0.22, height: 0.05)
        XCTAssertEqual(
            EdgeDeterministicGuardrails.classifyWeChatBubbleSpeaker(box: shortLeft, bgRgb: whiteBg),
            "[LEFT_BUBBLE/对方]"
        )

        // WeChat light-mode green self bubble (#95EC69) even if wide
        let wideRightGreen = CGRect(x: 0.18, y: 0.30, width: 0.68, height: 0.10)
        let lightGreenBg = EdgeRGBColor(r: 149, g: 236, b: 105)
        XCTAssertEqual(
            EdgeDeterministicGuardrails.classifyWeChatBubbleSpeaker(box: wideRightGreen, bgRgb: lightGreenBg),
            "[RIGHT_BUBBLE/我]"
        )

        // WeChat dark-mode green self bubble (#3EB575)
        let darkGreenBg = EdgeRGBColor(r: 62, g: 181, b: 117)
        XCTAssertEqual(
            EdgeDeterministicGuardrails.classifyWeChatBubbleSpeaker(box: longLeft, bgRgb: darkGreenBg),
            "[RIGHT_BUBBLE/我]"
        )

        // Quote block and system timestamp filtering
        XCTAssertEqual(EdgeDeterministicGuardrails.stripWeChatQuotedLine("「满子：明天见」"), "")
        XCTAssertTrue(EdgeDeterministicGuardrails.isSystemNoiseLine("昨天 21:30"))
        XCTAssertTrue(EdgeDeterministicGuardrails.isSystemNoiseLine("对方撤回了一条消息"))
    }

    func testFactLevelDualPassAgreementCatchesTabooPolarityAndPersonFlips() {
        let pass1 = #"{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[{"person_mention":"满子","fact_type":"taboo","polarity":"negative","title":"不吃香菜","content":"满子不吃香菜","confidence":0.95}]}"#
        let pass2Agree = #"{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[{"person_mention":"满子","fact_type":"taboo","polarity":"negative","title":"忌香菜","content":"不吃香菜","confidence":0.92}]}"#
        let pass2Flipped = #"{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[{"person_mention":"阿泽","fact_type":"preference","polarity":"positive","title":"喜欢香菜","content":"爱吃香菜","confidence":0.89}]}"#

        XCTAssertTrue(EdgePrearchiveEngine.checkFactLevelDualPassAgreement(pass1Json: pass1, pass2Json: pass2Agree))
        XCTAssertFalse(EdgePrearchiveEngine.checkFactLevelDualPassAgreement(pass1Json: pass1, pass2Json: pass2Flipped))
    }

    func testL1CrisisShortCircuitsWithoutInvokingLlm() async throws {
        let mock = MockEdgeLlamaBackend(cannedOutput: "{}")
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let engine = EdgePrearchiveEngine(deviceTier: .fullMultimodal, modelsDirectory: tmpDir, backend: mock)

        let outcome = try await engine.runPrearchiveWithTelemetry(
            task: .extractRecord,
            prompt: "我真的不想活了",
            rawText: "我真的不想活了",
            imageData: nil,
            scopedTier: "gold",
            isEvidence: false,
            grammarOverride: "root ::= \"{}\""
        )
        XCTAssertTrue(outcome.rawJson.contains(#""crisis_flag":true"#))
        XCTAssertEqual(outcome.meanLogprob, 0.0)
        XCTAssertEqual(outcome.secondPassAgreed, true)
        let loads = await mock.loadCount
        XCTAssertEqual(loads, 0)
    }

    func testSilverLifestylePhotoWithoutEvidenceTextIsIntercepted() {
        let faceOnly = EdgeVisionOCRResult(
            formattedTranscript: "",
            rawOcrText: "",
            bubbleCount: 0,
            containsHumanFace: true,
            meanConfidence: 0.0
        )
        XCTAssertTrue(
            EdgeDeterministicGuardrails.shouldInterceptSilverPhoto(
                tier: "silver",
                isEvidence: false,
                ocr: faceOnly
            )
        )

        let receiptEvidence = EdgeVisionOCRResult(
            formattedTranscript: "[LEFT_BUBBLE/对方] 微信转账1800元电子回单",
            rawOcrText: "微信转账1800元电子回单 2026-11-18",
            bubbleCount: 1,
            containsHumanFace: false,
            meanConfidence: 0.96
        )
        XCTAssertFalse(
            EdgeDeterministicGuardrails.shouldInterceptSilverPhoto(
                tier: "silver",
                isEvidence: true,
                ocr: receiptEvidence
            )
        )
    }

    func testEngineEmitsRealLogprobTelemetryAndTriggersFactDualPassOnTaboo() async throws {
        let pass1 = #"{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[{"person_mention":"满子","fact_type":"taboo","polarity":"negative","title":"不吃香菜","content":"满子不吃香菜","confidence":0.95}]}"#
        let pass2Disagree = #"{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[{"person_mention":"阿泽","fact_type":"taboo","polarity":"negative","title":"不吃香菜","content":"阿泽不吃香菜","confidence":0.91}]}"#
        let mock = MockEdgeLlamaBackend(responses: [
            EdgeGenerationResult(rawText: pass1, meanLogprob: -0.14, minTokenLogprob: -0.52, tokenEntropy: 0.21, generatedTokenCount: 40, elapsedMs: 95.0),
            EdgeGenerationResult(rawText: pass2Disagree, meanLogprob: -0.18, minTokenLogprob: -0.61, tokenEntropy: 0.25, generatedTokenCount: 40, elapsedMs: 92.0),
        ])
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        let dummyModel = tmpDir.appendingPathComponent(EdgeModelConfig.ultraEdge300mFilename)
        try Data("GGUF-DUMMY".utf8).write(to: dummyModel)

        let engine = EdgePrearchiveEngine(deviceTier: .ultraEdgeOnly4GB, modelsDirectory: tmpDir, backend: mock)
        let outcome = try await engine.runPrearchiveWithTelemetry(
            task: .extractRecord,
            prompt: "满子不吃香菜",
            rawText: "满子不吃香菜",
            imageData: nil,
            scopedTier: "gold",
            isEvidence: false,
            grammarOverride: "root ::= \"{}\""
        )
        XCTAssertEqual(outcome.meanLogprob, -0.14)
        XCTAssertEqual(outcome.minTokenLogprob, -0.52)
        XCTAssertEqual(outcome.tokenEntropy, 0.21)
        XCTAssertEqual(outcome.secondPassAgreed, false)
        let calls = await mock.generateCallCount
        XCTAssertEqual(calls, 2)

        await engine.unloadImmediately(reason: "memory_warning")
        let unloads = await mock.unloadCount
        XCTAssertEqual(unloads, 1)
    }

    func testDownloaderRejectsNonHttpsUrls() async throws {
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let engine = EdgePrearchiveEngine(deviceTier: .ultraEdgeOnly4GB, modelsDirectory: tmpDir)
        let httpUrl = URL(string: "http://example.com/model.gguf")!
        do {
            _ = try await engine.downloadModel(
                from: httpUrl,
                filename: EdgeModelConfig.ultraEdge300mFilename,
                expectedSha256: nil
            ) { _, _, _ in }
            XCTFail("Expected insecureDownloadURL error")
        } catch let err as EdgeInferenceError {
            XCTAssertEqual(err, .insecureDownloadURL)
        }
    }
}
