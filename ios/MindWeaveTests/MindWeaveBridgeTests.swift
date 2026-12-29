import Foundation
import XCTest
@testable import MindWeave

final class MindWeaveBridgeTests: XCTestCase {
    private var tempBundleDir: URL!

    override func setUpWithError() throws {
        try super.setUpWithError()
        let base = FileManager.default.temporaryDirectory
            .appendingPathComponent("mw-bridge-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        tempBundleDir = base
    }

    override func tearDownWithError() throws {
        if let dir = tempBundleDir {
            try? FileManager.default.removeItem(at: dir)
        }
        try super.tearDownWithError()
    }

    // MARK: - 1. MindWeaveSchemeHandler: CSP, no-cache, ACAO, 2 MB RAM cache cap

    func testBundledIndexHTMLInjectsStrictCSPNoCacheAndAppOriginACAO() throws {
        let html = "<!doctype html><html><body>MindWeave</body></html>"
        let indexURL = tempBundleDir.appendingPathComponent("index.html")
        try Data(html.utf8).write(to: indexURL)

        let payload = MindWeaveSchemeHandler.loadBundledAsset(
            bundleRoot: tempBundleDir,
            relativePath: "index.html"
        )

        XCTAssertEqual(payload.statusCode, 200)
        XCTAssertEqual(payload.headers["Cache-Control"], "no-cache")
        XCTAssertEqual(payload.headers["Access-Control-Allow-Origin"], "mindweave://app")
        XCTAssertNotEqual(payload.headers["Access-Control-Allow-Origin"], "*")
        XCTAssertEqual(payload.headers["X-Content-Type-Options"], "nosniff")
        XCTAssertEqual(payload.headers["Referrer-Policy"], "no-referrer")

        let csp = try XCTUnwrap(payload.headers["Content-Security-Policy"])
        XCTAssertTrue(csp.contains("default-src 'self'"))
        XCTAssertTrue(csp.contains("script-src 'self'"))
        XCTAssertTrue(csp.contains("script-src-attr 'none'"))
        XCTAssertTrue(csp.contains("object-src 'none'"))
        XCTAssertTrue(csp.contains("frame-ancestors 'none'"))
    }

    func testBundledScriptUsesNoCacheInsteadOfOneYearImmutableAndCachesUpToTwoMB() throws {
        let scriptsDir = tempBundleDir.appendingPathComponent("scripts", isDirectory: true)
        try FileManager.default.createDirectory(at: scriptsDir, withIntermediateDirectories: true)
        let bridgeURL = scriptsDir.appendingPathComponent("native_bridge.mjs")
        try Data("export const ready = true;\n".utf8).write(to: bridgeURL)

        let payload = MindWeaveSchemeHandler.loadBundledAsset(
            bundleRoot: tempBundleDir,
            relativePath: "scripts/native_bridge.mjs"
        )

        XCTAssertEqual(payload.statusCode, 200)
        XCTAssertEqual(payload.headers["Cache-Control"], "no-cache")
        XCTAssertFalse((payload.headers["Cache-Control"] ?? "").contains("immutable"))
        XCTAssertFalse((payload.headers["Cache-Control"] ?? "").contains("31536000"))
        XCTAssertEqual(payload.headers["Access-Control-Allow-Origin"], "mindweave://app")
        XCTAssertEqual(MindWeaveSchemeHandler.maxCachedAssetBytes, 2 * 1024 * 1024)
    }

    // MARK: - 2. MindWeaveSchemeHandler: RFC 9110 Range 206 & 416

    func testBundledAssetRange206AndUnsatisfiable416() throws {
        let content = Data("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ".utf8)
        let binURL = tempBundleDir.appendingPathComponent("sample.bin")
        try content.write(to: binURL)

        let partial = MindWeaveSchemeHandler.loadBundledAsset(
            bundleRoot: tempBundleDir,
            relativePath: "sample.bin",
            rangeHeader: "bytes=10-19"
        )
        XCTAssertEqual(partial.statusCode, 206)
        XCTAssertEqual(String(data: partial.body, encoding: .utf8), "ABCDEFGHIJ")
        XCTAssertEqual(partial.headers["Content-Range"], "bytes 10-19/\(content.count)")
        XCTAssertEqual(partial.headers["Content-Length"], "10")
        XCTAssertEqual(partial.headers["Access-Control-Allow-Origin"], "mindweave://app")
        XCTAssertEqual(partial.headers["Cache-Control"], "no-cache")

        let invalid = MindWeaveSchemeHandler.loadBundledAsset(
            bundleRoot: tempBundleDir,
            relativePath: "sample.bin",
            rangeHeader: "bytes=999-1200"
        )
        XCTAssertEqual(invalid.statusCode, 416)
        XCTAssertEqual(invalid.headers["Content-Range"], "bytes */\(content.count)")
        XCTAssertTrue(invalid.body.isEmpty)
    }

    // MARK: - 3. MindWeaveSchemeHandler: Symlink Escape & Traversal Containment

    func testBundledAssetBlocksTraversalAndSymlinkEscape() throws {
        let outsideFile = FileManager.default.temporaryDirectory
            .appendingPathComponent("mw-outside-\(UUID().uuidString).txt")
        try Data("TOP_SECRET".utf8).write(to: outsideFile)
        defer { try? FileManager.default.removeItem(at: outsideFile) }

        let escapingLink = tempBundleDir.appendingPathComponent("escape.txt")
        try FileManager.default.createSymbolicLink(at: escapingLink, withDestinationURL: outsideFile)

        let symlinkPayload = MindWeaveSchemeHandler.loadBundledAsset(
            bundleRoot: tempBundleDir,
            relativePath: "escape.txt"
        )
        XCTAssertEqual(symlinkPayload.statusCode, 403)

        let traversalPayload = MindWeaveSchemeHandler.loadBundledAsset(
            bundleRoot: tempBundleDir,
            relativePath: "../../etc/passwd"
        )
        XCTAssertEqual(traversalPayload.statusCode, 403)
    }

    // MARK: - 4. MindWeaveSchemeHandler: /readyz Primary Probe & Cloud Run Guard

    func testReadyzIsProxiedAndProbedFirstBeforeHealthz() throws {
        XCTAssertTrue(MindWeaveSchemeHandler.shouldProxy(path: "/readyz"))
        XCTAssertTrue(MindWeaveSchemeHandler.shouldProxy(path: "/healthz"))
        XCTAssertTrue(MindWeaveSchemeHandler.shouldProxy(path: "/v1/auth/capabilities"))
        XCTAssertFalse(MindWeaveSchemeHandler.shouldProxy(path: "/scripts/app.mjs"))

        let cloudRunBase = try XCTUnwrap(URL(string: "https://mindweave-backend-kou46qyjxa-de.a.run.app"))
        let cloudRunProbes = MindWeaveSchemeHandler.healthProbeURLs(for: cloudRunBase)
        XCTAssertEqual(cloudRunProbes.first?.path, "/readyz")
        XCTAssertFalse(
            MindWeaveSchemeHandler.shouldFallbackToHealthz(readyzStatusCode: 503, baseURL: cloudRunBase),
            "Cloud Run GFE intercepts /healthz with 404; must not fall back on *.run.app"
        )
        XCTAssertFalse(
            MindWeaveSchemeHandler.shouldFallbackToHealthz(readyzStatusCode: 404, baseURL: cloudRunBase)
        )

        let localBase = try XCTUnwrap(URL(string: "http://127.0.0.1:8000"))
        let localProbes = MindWeaveSchemeHandler.healthProbeURLs(for: localBase)
        XCTAssertEqual(localProbes.map(\.path), ["/readyz", "/healthz"])
        XCTAssertTrue(
            MindWeaveSchemeHandler.shouldFallbackToHealthz(readyzStatusCode: 404, baseURL: localBase)
        )
        XCTAssertFalse(
            MindWeaveSchemeHandler.shouldFallbackToHealthz(readyzStatusCode: 200, baseURL: localBase)
        )
    }

    // MARK: - 5. BiometricLockManager: Fail-Closed passcodeFallback

    @MainActor
    func testBiometricPasscodeFallbackKeepsCurtainClosedUntilReauthConfirmed() {
        let suiteName = "app.mindweave.tests.bio.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defaults.set(true, forKey: BiometricLockManager.storageKey)
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let manager = BiometricLockManager(
            userDefaults: defaults,
            biometryInfoProvider: { (available: false, kind: "none", label: "未开启设备锁") }
        )

        XCTAssertTrue(manager.isEnabled)
        XCTAssertTrue(manager.isLocked)
        XCTAssertTrue(manager.shouldCoverContent)
        XCTAssertTrue(manager.isPasscodeUnavailable)

        var capturedNotice: String?
        var capturedLiftCurtain: (@MainActor () -> Void)?
        manager.onPasscodeDisabledFallback = { notice, liftCurtain in
            capturedNotice = notice
            capturedLiftCurtain = liftCurtain
        }

        manager.recoverFromUnavailablePasscode()

        // Crash-window safe: BOTH curtain AND persisted App Lock flag MUST stay true until async cache/JS wipe confirms!
        XCTAssertTrue(manager.isEnabled, "App Lock flag must remain enabled until async wipe completes")
        XCTAssertTrue(
            defaults.bool(forKey: BiometricLockManager.storageKey),
            "Persisted storageKey MUST stay true until completePasscodeFallbackAfterReauthReady() runs"
        )
        XCTAssertTrue(manager.isAwaitingReauthFallback)
        XCTAssertTrue(manager.shouldCoverContent, "Curtain MUST stay up before JS Auth Gate confirms re-auth!")
        XCTAssertNotNil(capturedNotice)
        XCTAssertNotNil(capturedLiftCurtain)

        // Scene phase transition while awaiting reauth MUST NOT drop the privacy curtain!
        manager.handleScenePhaseChange(.active)
        XCTAssertTrue(manager.shouldCoverContent)

        // Only once native cache purge + JS Auth Gate confirmation invokes completion may lock disable & curtain lift.
        capturedLiftCurtain?()
        XCTAssertFalse(manager.isEnabled)
        XCTAssertFalse(defaults.bool(forKey: BiometricLockManager.storageKey))
        XCTAssertFalse(manager.isAwaitingReauthFallback)
        XCTAssertFalse(manager.shouldCoverContent)
        XCTAssertFalse(manager.isLocked)
    }

    // MARK: - 6. NativeUICoordinator: Explicit silver_evidence Policy

    func testPhotoPickerAllowsSilverEvidenceWithoutCrystalSpoofing() {
        XCTAssertFalse(
            NativeUICoordinator.allowsPhotoPicker(tier: "silver", purpose: nil),
            "Silver Shield lifestyle/portrait picker must remain blocked"
        )
        XCTAssertFalse(
            NativeUICoordinator.allowsPhotoPicker(tier: "silver", purpose: "portrait"),
            "Silver Shield non-evidence purpose must remain blocked"
        )
        XCTAssertTrue(
            NativeUICoordinator.allowsPhotoPicker(tier: "silver", purpose: "silver_evidence"),
            "Silver Shield explicit purpose=silver_evidence must be allowed without spoofing tier=crystal"
        )
        XCTAssertTrue(
            NativeUICoordinator.allowsPhotoPicker(tier: "gold", purpose: nil)
        )
    }

    // MARK: - 7. NativeAuthCoordinator: Sign in with Apple Payload Contract

    func testSignInWithApplePayloadMatchesBackendContract() {
        let okPayload = NativeAuthCoordinator.buildAppleAuthResultPayload(
            reqId: "req-1",
            identityTokenData: Data("eyJhbGciOiJSUzI1NiJ9.test.sig".utf8),
            authorizationCodeData: Data("auth-code-123".utf8),
            email: "youth@privaterelay.appleid.com",
            userIdentifier: "001234.abcd.5678"
        )
        XCTAssertEqual(okPayload["type"] as? String, "auth.appleResult")
        XCTAssertEqual(okPayload["ok"] as? Bool, true)
        XCTAssertEqual(okPayload["identityToken"] as? String, "eyJhbGciOiJSUzI1NiJ9.test.sig")
        XCTAssertEqual(okPayload["authorizationCode"] as? String, "auth-code-123")
        XCTAssertEqual(okPayload["displayEmail"] as? String, "youth@privaterelay.appleid.com")

        let missingPayload = NativeAuthCoordinator.buildAppleAuthResultPayload(
            reqId: "req-2",
            identityTokenData: nil,
            authorizationCodeData: nil,
            email: nil,
            userIdentifier: "001234"
        )
        XCTAssertEqual(missingPayload["ok"] as? Bool, false)
        XCTAssertEqual(missingPayload["error"] as? String, "missing_identity_token")
    }
}
