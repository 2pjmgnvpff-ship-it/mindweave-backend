import Foundation
import XCTest
@testable import MindWeave

private actor MockEdgeLlamaBackend: EdgeLlamaBackend {
    nonisolated let isRuntimeLinked: Bool = true
    private(set) var loadCount: Int = 0
    private(set) var unloadCount: Int = 0
    private(set) var lastMmprojUsed: URL?
    private(set) var lastGrammar: String = ""
    let cannedOutput: String

    init(cannedOutput: String) {
        self.cannedOutput = cannedOutput
    }

    func loadLlm(at modelURL: URL, ctxSize: Int) async throws {
        _ = (modelURL, ctxSize)
        loadCount += 1
    }

    func generate(
        request: EdgeInferenceRequest,
        mmprojURL: URL?,
        allowSplitMmproj: Bool
    ) async throws -> String {
        _ = allowSplitMmproj
        lastMmprojUsed = mmprojURL
        lastGrammar = request.grammar
        return cannedOutput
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

    func testL1CrisisShortCircuitsWithoutInvokingLlm() async throws {
        let mock = MockEdgeLlamaBackend(cannedOutput: "{}")
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let engine = EdgePrearchiveEngine(deviceTier: .fullMultimodal, modelsDirectory: tmpDir, backend: mock)

        let out = try await engine.runPrearchive(
            task: .extractRecord,
            prompt: "我真的不想活了",
            rawText: "我真的不想活了",
            imageData: nil,
            scopedTier: "gold",
            isEvidence: false,
            grammarOverride: "root ::= \"{}\""
        )
        XCTAssertTrue(out.contains(#""crisis_flag":true"#))
        let loads = await mock.loadCount
        XCTAssertEqual(loads, 0)
    }

    func testSilverLifestylePhotoWithoutEvidenceTextIsIntercepted() {
        let faceOnly = EdgeVisionOCRResult(
            formattedTranscript: "",
            rawOcrText: "",
            bubbleCount: 0,
            containsHumanFace: true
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
            containsHumanFace: false
        )
        XCTAssertFalse(
            EdgeDeterministicGuardrails.shouldInterceptSilverPhoto(
                tier: "silver",
                isEvidence: true,
                ocr: receiptEvidence
            )
        )
    }

    func testEngineLoadsGbnfAndUnloadsOnMemoryWarning() async throws {
        let expected = #"{"safety_flag":"normal","crisis_flag":false,"is_venting_or_irony":false,"needs_disambiguation":false,"scoped_person_locked":false,"suggest_new_person":null,"persons":[],"facts":[]}"#
        let mock = MockEdgeLlamaBackend(cannedOutput: expected)
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        let dummyModel = tmpDir.appendingPathComponent("mw-prearchive-qwen3vl-2b-q4_k_m.gguf")
        try Data("GGUF-DUMMY".utf8).write(to: dummyModel)

        let engine = EdgePrearchiveEngine(deviceTier: .textWithVisionFallback, modelsDirectory: tmpDir, backend: mock)
        let res = try await engine.runPrearchive(
            task: .extractRecord,
            prompt: "满子不吃香菜",
            rawText: "满子不吃香菜",
            imageData: nil,
            scopedTier: "gold",
            isEvidence: false,
            grammarOverride: "root ::= \"{}\""
        )
        XCTAssertEqual(res, expected)
        let loads = await mock.loadCount
        XCTAssertEqual(loads, 1)

        await engine.unloadImmediately(reason: "memory_warning")
        let unloads = await mock.unloadCount
        XCTAssertEqual(unloads, 1)
    }
}
