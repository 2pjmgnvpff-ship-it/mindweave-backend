import Foundation
import UIKit
import XCTest

private final class SyncHTTPBox: @unchecked Sendable {
    private let lock = NSLock()
    private var storedData: Data?
    private var storedStatus: Int = 0
    private var storedError: String?

    func complete(data: Data?, status: Int, error: String?) {
        lock.lock()
        self.storedData = data
        self.storedStatus = status
        self.storedError = error
        lock.unlock()
    }

    func snapshot() -> (data: Data?, status: Int, error: String?) {
        lock.lock()
        defer { lock.unlock() }
        return (storedData, storedStatus, storedError)
    }
}

/// Real Apple iOS Simulator Launch-Ready Consumer & Colloquial Human-Speech Evaluation (`MindWeave`).
///
/// Exercises:
/// - Step A: Cold launch -> consumer copy purity & zero-demo audit on Auth Gate -> real Email OTP
///   typed key-by-key on iOS software keyboard (fetched out-of-band from live SMTP mailbox) ->
///   clean 0-friend Welcome screen (zero `载入示范手帐`, zero dev shortcuts).
/// - Step B: Physical `#dockVoiceOrb` tap on 0-friend cold start -> live Colloquial Clip 1 (`26.34s`,
///   `阿哲` + `小鹿` Livehouse & late-night skewers) played into macOS `BlackHole 2ch` virtual mic ->
///   manual Stop -> Save (`记下来`) -> live backend Gemini ASR & pre-archive multi-person routing inspection.
/// - Step C: Navigate `小鹿` & `阿哲` -> physical `#dockVoiceOrb` long-press + slide-up Split-Arc lock
///   for Colloquial Clip 2 (`25.57s`, `小鹿` Dali trip & `"下周五，哦不对是下周六"` self-correction) ->
///   voice capsule playback in Folio -> physical `#dockVoiceOrb` continuous press-and-hold for
///   Colloquial Clip 3 (`22.95s`, `阿哲` solar Jan 15 birthday + `陈默` Geisha coffee) -> inspect
///   Folio (`纸页`), Season (`拾光`), Moments (`友圈近况`), Dossier (`人物档案`), and Inbox (`待确认分拣`).
/// - Step D: Create `银箭` person (`周总监`) -> physical voice capture of Colloquial Clip 4 (`23.55s`,
///   11pm scope-flip & formal email boundary trail) -> verify fluted glass veil, Stealth PIN `0000`,
///   and zero leak into Moments (`友圈近况`).
/// - Step E: Open Cupid (`丘比特`) -> switch to `🌐 全局友圈` -> tap Cupid voice input / speak Colloquial
///   Clip 5 (`15.13s`, next week's hangout with `小鹿` & `阿哲` + returning film camera) -> verify
///   live Gemini SSE streaming reply, cross-friend recall, and citation drawer.
final class MindWeaveLaunchVoiceEvalTests: XCTestCase {

    private nonisolated static func syncHTTPRequest(
        url: URL,
        method: String = "GET",
        headers: [String: String] = [:],
        jsonBody: [String: Any]? = nil,
        timeout: TimeInterval = 45.0
    ) -> (json: [String: Any], status: Int, rawText: String) {
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.timeoutInterval = timeout
        for (k, v) in headers {
            req.setValue(v, forHTTPHeaderField: k)
        }
        if let jsonBody,
           let encoded = try? JSONSerialization.data(withJSONObject: jsonBody, options: []) {
            req.httpBody = encoded
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }

        let box = SyncHTTPBox()
        let sem = DispatchSemaphore(value: 0)
        let task = URLSession.shared.dataTask(with: req) { data, resp, err in
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            box.complete(data: data, status: code, error: err?.localizedDescription)
            sem.signal()
        }
        task.resume()
        _ = sem.wait(timeout: .now() + timeout + 2.0)

        let snap = box.snapshot()
        let raw = snap.data.flatMap { String(data: $0, encoding: .utf8) } ?? ""
        if let data = snap.data,
           let parsed = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any] {
            return (parsed, snap.status, raw)
        }
        return (["ok": false, "error": snap.error ?? "non_json_response"], snap.status, raw)
    }

    private nonisolated static func loadBundledTargetConfig() -> [String: String] {
        let bundle = Bundle(for: MindWeaveLaunchVoiceEvalTests.self)
        let candidateURL = bundle.url(forResource: "live_eval_target", withExtension: "json")
            ?? bundle.url(forResource: "live_eval_target", withExtension: "json", subdirectory: "VoiceFixtures")
        guard let url = candidateURL,
              let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any] else {
            return [:]
        }
        var out: [String: String] = [:]
        for (k, v) in obj {
            if let s = v as? String {
                out[k] = s
            }
        }
        return out
    }

    @MainActor
    func testLaunchReadyConsumerColloquialVoiceJourney() throws {
        continueAfterFailure = false

        let env = ProcessInfo.processInfo.environment
        let bundledCfg = Self.loadBundledTargetConfig()
        let liveAPIBaseURL = (env["MW_LIVE_API_BASE_URL"] ?? bundledCfg["liveApiBaseUrl"] ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let helperBaseURL = (env["MW_AUDIO_HELPER_URL"] ?? bundledCfg["audioHelperUrl"] ?? "http://127.0.0.1:18999")
            .trimmingCharacters(in: .whitespacesAndNewlines)

        XCTAssertFalse(
            liveAPIBaseURL.isEmpty,
            "MW_LIVE_API_BASE_URL (or VoiceFixtures/live_eval_target.json) MUST point to live launch-ready HTTPS backend"
        )

        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        _ = addUIInterruptionMonitor(withDescription: "iOS TCC Permission Alert") { alert in
            for label in ["允许", "好", "Allow", "OK", "使用 App 时允许", "Allow While Using App"] {
                let btn = alert.buttons[label]
                if btn.exists {
                    btn.tap()
                    return true
                }
            }
            return false
        }

        let app = XCUIApplication()
        app.launchArguments = [
            "-app.mindweave.apiBaseURL", liveAPIBaseURL,
            "-app.mindweave.consumerLaunchMode", "YES",
            "-AppleLanguages", "(zh-Hans)",
            "-AppleLocale", "zh_CN",
        ]

        var stepIndex = 0

        func pause(_ seconds: TimeInterval = 0.65) {
            Thread.sleep(forTimeInterval: seconds)
        }

        func dismissSystemPermissionAlertsIfPresent() {
            let alert = springboard.alerts.firstMatch
            guard alert.exists else { return }
            for _ in 0..<3 {
                guard springboard.alerts.firstMatch.exists else { break }
                var tapped = false
                for label in ["允许", "好", "Allow", "OK", "使用 App 时允许", "Allow While Using App"] {
                    let btn = springboard.alerts.firstMatch.buttons[label]
                    if btn.exists {
                        btn.tap()
                        tapped = true
                        pause(0.45)
                        break
                    }
                }
                if !tapped { break }
            }
        }

        @discardableResult
        func helperGET(_ pathAndQuery: String, timeout: TimeInterval = 35.0) -> [String: Any] {
            guard let url = URL(string: "\(helperBaseURL)\(pathAndQuery)") else {
                return ["ok": false, "error": "bad_helper_url"]
            }
            return Self.syncHTTPRequest(url: url, method: "GET", timeout: timeout).json
        }

        func recordObservation(_ step: String, _ payload: [String: Any]) {
            guard let url = URL(string: "\(helperBaseURL)/log") else { return }
            var body = payload
            body["step"] = step
            body["epoch"] = Date().timeIntervalSince1970
            _ = Self.syncHTTPRequest(url: url, method: "POST", jsonBody: body, timeout: 10.0)
        }

        func markAndSnap(_ name: String, hold: TimeInterval = 0.75) {
            stepIndex += 1
            let prefix = String(format: "%02d", stepIndex)
            let fullTag = "\(prefix)_\(name)"
            let ts = String(format: "%.3f", Date().timeIntervalSince1970)
            print("MW_STEP_MARK|\(fullTag)|\(ts)")
            fflush(stdout)
            let encoded = fullTag.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? fullTag
            _ = helperGET("/screenshot?name=\(encoded)", timeout: 15.0)
            if hold > 0 {
                Thread.sleep(forTimeInterval: hold)
            }
        }

        func startClipPlayback(_ clipId: String, delayMs: Int = 220) -> Double {
            let res = helperGET("/play?clip=\(clipId)&delay_ms=\(delayMs)&wait=0", timeout: 15.0)
            let ok = (res["ok"] as? Bool) ?? false
            XCTAssertTrue(ok, "macOS BlackHole 2ch audio cue helper must start playing \(clipId): \(res)")
            return (res["duration_sec"] as? NSNumber)?.doubleValue ?? 24.0
        }

        func waitUntilClipPlaybackFinishes(timeout: TimeInterval = 45.0) {
            let deadline = Date().addingTimeInterval(timeout)
            while Date() < deadline {
                dismissSystemPermissionAlertsIfPresent()
                let st = helperGET("/status", timeout: 10.0)
                let playing = (st["playing"] as? Bool) ?? false
                if !playing {
                    return
                }
                Thread.sleep(forTimeInterval: 0.45)
            }
            _ = helperGET("/stop", timeout: 8.0)
        }

        func fetchRealEmailOTP(for email: String, timeout: TimeInterval = 30.0) -> String {
            let encoded = email.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? email
            let deadline = Date().addingTimeInterval(timeout)
            while Date() < deadline {
                let res = helperGET("/otp?email=\(encoded)", timeout: 12.0)
                if let code = res["code"] as? String, code.count == 6, code.allSatisfy(\.isNumber) {
                    return code
                }
                Thread.sleep(forTimeInterval: 0.8)
            }
            XCTFail("Timed out waiting for real 6-digit Email OTP for \(email) from live SMTP mailbox")
            return ""
        }

        // Verify macOS virtual audio helper & BlackHole 2ch routing before launching MindWeave.app
        let health = helperGET("/health", timeout: 15.0)
        print("MW_AUDIO_HELPER_HEALTH|\(health)")
        fflush(stdout)
        XCTAssertEqual(health["ok"] as? Bool, true, "macOS BlackHole 2ch audio helper must be healthy")

        func isOnScreen(_ frame: CGRect) -> Bool {
            let screenW = max(app.frame.width, 375)
            let screenH = max(app.frame.height, 800)
            return frame.width > 1
                && frame.height > 1
                && frame.midX >= 4
                && frame.midX <= (screenW - 4)
                && frame.midY >= 16
                && frame.midY <= (screenH - 16)
        }

        func interactiveQueries(matching pred: NSPredicate) -> [XCUIElementQuery] {
            return [
                app.buttons.matching(pred),
                app.switches.matching(pred),
                app.descendants(matching: .toggle).matching(pred),
                app.radioButtons.matching(pred),
                app.menuItems.matching(pred),
                app.tabs.matching(pred),
                app.checkBoxes.matching(pred),
                app.otherElements.matching(pred),
            ]
        }

        func pickBestMatch(from query: XCUIElementQuery) -> (best: XCUIElement?, fallback: XCUIElement?) {
            let first = query.firstMatch
            guard first.exists else { return (nil, nil) }
            if first.isHittable && isOnScreen(first.frame) {
                return (first, first)
            }
            for i in 1..<5 {
                let cand = query.element(boundBy: i)
                if cand.exists && cand.isHittable && isOnScreen(cand.frame) {
                    return (cand, first)
                }
            }
            return (nil, first)
        }

        func firstButton(containing text: String, timeout: TimeInterval = 15) -> XCUIElement {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", text)
            let queries = interactiveQueries(matching: pred)
            let deadline = Date().addingTimeInterval(timeout)
            let pollInterval: TimeInterval = timeout > 20 ? 0.5 : 0.25
            var bestFallback: XCUIElement?

            while true {
                for query in queries {
                    let result = pickBestMatch(from: query)
                    if let best = result.best {
                        return best
                    }
                    if bestFallback == nil, let fb = result.fallback {
                        bestFallback = fb
                    }
                }
                if Date() >= deadline {
                    return bestFallback ?? queries[0].firstMatch
                }
                Thread.sleep(forTimeInterval: pollInterval)
            }
        }

        func firstButtonMatchingAny(_ candidates: [String], timeout: TimeInterval = 15) -> XCUIElement {
            let deadline = Date().addingTimeInterval(timeout)
            while true {
                for text in candidates {
                    let btn = firstButton(containing: text, timeout: 0.4)
                    if btn.exists && isOnScreen(btn.frame) {
                        return btn
                    }
                }
                if Date() >= deadline {
                    return firstButton(containing: candidates[0], timeout: 0.5)
                }
                Thread.sleep(forTimeInterval: 0.3)
            }
        }

        func waitForButtonToDisappear(containing text: String, timeout: TimeInterval = 45) -> Bool {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", text)
            let deadline = Date().addingTimeInterval(timeout)
            while true {
                let btn = app.buttons.matching(pred).firstMatch
                let sw = app.switches.matching(pred).firstMatch
                let visibleBtn = btn.exists && isOnScreen(btn.frame)
                let visibleSw = sw.exists && isOnScreen(sw.frame)
                if !visibleBtn && !visibleSw {
                    return true
                }
                if Date() >= deadline {
                    return !visibleBtn && !visibleSw
                }
                Thread.sleep(forTimeInterval: 0.4)
            }
        }

        func firstStaticText(containing text: String, timeout: TimeInterval = 12) -> XCUIElement {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", text)
            let el = app.staticTexts.matching(pred).firstMatch
            if el.waitForExistence(timeout: min(3.0, timeout)) {
                return el
            }
            let linkMatch = app.links.matching(pred).firstMatch
            if linkMatch.waitForExistence(timeout: min(1.5, max(0.5, timeout - 3.0))) {
                return linkMatch
            }
            let otherMatch = app.otherElements.matching(pred).firstMatch
            if otherMatch.waitForExistence(timeout: min(1.5, max(0.5, timeout - 4.5))) {
                return otherMatch
            }
            if timeout > 6.0, el.waitForExistence(timeout: timeout - 6.0) {
                return el
            }
            return el
        }

        func anyVisibleTextContains(_ substring: String) -> Bool {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", substring)
            let st = app.staticTexts.matching(pred).firstMatch
            if st.exists && isOnScreen(st.frame) { return true }
            let bt = app.buttons.matching(pred).firstMatch
            if bt.exists && isOnScreen(bt.frame) { return true }
            return false
        }

        func scrollFeed(up: Bool) {
            let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: up ? 0.74 : 0.28))
            let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: up ? 0.24 : 0.76))
            start.press(forDuration: 0.05, thenDragTo: end)
            pause(0.65)
        }

        @discardableResult
        func tapElement(_ el: XCUIElement, label: String, settle: TimeInterval = 0.85) -> Bool {
            guard el.exists else {
                print("MW_TAP_MISS|\(label)")
                fflush(stdout)
                return false
            }
            let f = el.frame
            print("MW_TAP|\(label)|x=\(Int(f.origin.x))|y=\(Int(f.origin.y))|w=\(Int(f.size.width))|h=\(Int(f.size.height))|hittable=\(el.isHittable)")
            fflush(stdout)
            if el.isHittable {
                el.tap()
            } else {
                el.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
            }
            pause(settle)
            dismissSystemPermissionAlertsIfPresent()
            return true
        }

        @discardableResult
        func tapButton(containing text: String, timeout: TimeInterval = 15, settle: TimeInterval = 0.85) -> Bool {
            let btn = firstButton(containing: text, timeout: timeout)
            guard btn.exists && isOnScreen(btn.frame) else {
                print("MW_TAP_MISS|\(text)")
                fflush(stdout)
                return false
            }
            return tapElement(btn, label: text, settle: settle)
        }

        @discardableResult
        func tapAnyButton(_ candidates: [String], timeout: TimeInterval = 15, settle: TimeInterval = 0.85) -> Bool {
            let btn = firstButtonMatchingAny(candidates, timeout: timeout)
            guard btn.exists && isOnScreen(btn.frame) else {
                print("MW_TAP_MISS_ANY|\(candidates.joined(separator: "/"))")
                fflush(stdout)
                return false
            }
            return tapElement(btn, label: candidates.first ?? "btn", settle: settle)
        }

        func dismissKeyboardTutorialIfNeeded() {
            for label in ["Continue", "继续", "Not Now", "以后再说", "Speed up typing"] {
                let btn = app.buttons[label]
                if btn.exists && btn.isHittable {
                    btn.tap()
                    pause(0.4)
                    return
                }
            }
        }

        func dismissKeyboardSafely() {
            guard app.keyboards.count > 0 else { return }
            let doneById = app.toolbars.buttons["mindweave.keyboardDone"]
            if doneById.exists && doneById.isHittable {
                doneById.tap()
                pause(0.45)
                if app.keyboards.count == 0 { return }
            }
            for label in ["完成", "Done", "Hide keyboard", "关闭键盘"] {
                let tbBtn = app.toolbars.buttons[label]
                if tbBtn.exists && tbBtn.isHittable {
                    tbBtn.tap()
                    pause(0.45)
                    if app.keyboards.count == 0 { return }
                }
            }
        }

        @discardableResult
        func typeOnRealIOSKeyboard(_ text: String, into element: XCUIElement, clearFirst: Bool = false) -> Bool {
            guard element.waitForExistence(timeout: 15) else { return false }
            if element.isHittable {
                element.tap()
            } else {
                element.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
            }
            pause(0.55)
            dismissKeyboardTutorialIfNeeded()

            if clearFirst {
                let placeholder = element.placeholderValue ?? ""
                if let current = element.value as? String, !current.isEmpty, current != placeholder {
                    let deletes = String(repeating: XCUIKeyboardKey.delete.rawValue, count: min(current.count + 4, 80))
                    element.typeText(deletes)
                    pause(0.25)
                }
            }

            if text.allSatisfy({ $0.isASCII }) {
                element.typeText(text)
                pause(0.45)
                return true
            }

            // Fallback for Chinese text when needed
            UIPasteboard.general.string = text
            pause(0.2)
            element.coordinate(withNormalizedOffset: CGVector(dx: 0.28, dy: 0.32)).press(forDuration: 0.8)
            pause(0.35)
            for label in ["粘贴", "Paste"] {
                let mi = app.menuItems[label]
                if mi.waitForExistence(timeout: 1.5) {
                    mi.tap()
                    pause(0.5)
                    return true
                }
                let bt = app.buttons[label]
                if bt.exists && bt.isHittable {
                    bt.tap()
                    pause(0.5)
                    return true
                }
            }
            element.typeText(text)
            pause(0.45)
            return true
        }

        func acceptAuthConsent() {
            let consentSwitch = app.switches.firstMatch
            if consentSwitch.waitForExistence(timeout: 4) {
                let val = (consentSwitch.value as? String) ?? ""
                if val != "1" && val.lowercased() != "true" {
                    consentSwitch.tap()
                    pause(0.35)
                }
                return
            }
            let consentCheck = app.checkBoxes.firstMatch
            if consentCheck.waitForExistence(timeout: 2) {
                let val = (consentCheck.value as? String) ?? ""
                if val != "1" && val.lowercased() != "true" {
                    consentCheck.tap()
                    pause(0.35)
                }
                return
            }
            let consentText = firstStaticText(containing: "我已阅读并同意", timeout: 6)
            XCTAssertTrue(consentText.exists, "Auth Gate MUST display user privacy consent checkbox")
            consentText.tap()
            pause(0.35)
        }

        func findDockVoiceOrb(timeout: TimeInterval = 15) -> XCUIElement {
            return firstButtonMatchingAny(
                ["按住多人语音分拣或轻点立即录音", "多人语音", "立即录音", "语音速记"],
                timeout: timeout
            )
        }

        // =====================================================================
        // STEP A: Cold Launch -> Consumer Purity Audit on Auth Gate -> Real Email OTP Typed on iOS Keyboard -> Clean 0-Friend Welcome
        // =====================================================================
        app.launch()
        dismissSystemPermissionAlertsIfPresent()

        let emailField = app.textFields.firstMatch
        XCTAssertTrue(emailField.waitForExistence(timeout: 35), "Step A: Auth Gate email field MUST render on cold launch")
        pause(1.0)
        markAndSnap("stepA_01_auth_gate_cold_launch", hold: 0.9)

        // Verify ZERO demo buttons & ZERO dev jargon on Auth Gate
        let leakedGuestBtn = anyVisibleTextContains("立即体验示范手帐")
        let leakedDevFill = anyVisibleTextContains("一键填入")
        let leakedLocalHint = anyVisibleTextContains("本地体验环境")
        let leakedDekJargon = anyVisibleTextContains("DEK") || anyVisibleTextContains("SHA-256") || anyVisibleTextContains("GB 45438")
        recordObservation("stepA_auth_gate_purity", [
            "leakedGuestBtn": leakedGuestBtn,
            "leakedDevFill": leakedDevFill,
            "leakedLocalHint": leakedLocalHint,
            "leakedDekJargon": leakedDekJargon,
        ])
        XCTAssertFalse(leakedGuestBtn, "Step A Purity: Auth Gate MUST NOT expose '立即体验示范手帐' demo shortcut")
        XCTAssertFalse(leakedDevFill, "Step A Purity: Auth Gate MUST NOT expose '一键填入' dev shortcut")
        XCTAssertFalse(leakedLocalHint, "Step A Purity: Auth Gate MUST NOT expose '本地体验环境' dev note")

        let runNonce = Int(Date().timeIntervalSince1970) % 100000
        let consumerEmail = "consumer.\(runNonce)@mindweave.app"
        XCTAssertTrue(
            typeOnRealIOSKeyboard(consumerEmail, into: emailField, clearFirst: true),
            "Step A: Must type real consumer email on iOS software keyboard"
        )
        XCTAssertGreaterThan(app.keyboards.count, 0, "Step A: Real iOS software keyboard MUST be visible while typing email")
        markAndSnap("stepA_02_auth_email_ios_keyboard", hold: 0.8)
        dismissKeyboardSafely()

        acceptAuthConsent()
        XCTAssertTrue(
            tapButton(containing: "发送验证码", timeout: 15, settle: 1.5),
            "Step A: Tap 发送验证码 to dispatch real SMTP OTP"
        )
        XCTAssertFalse(
            anyVisibleTextContains("轻点登录") || anyVisibleTextContains("一键填入"),
            "Step A Purity: Prod backend MUST NOT leak dev OTP autofill hint into UI"
        )

        let otpCode = fetchRealEmailOTP(for: consumerEmail, timeout: 35.0)
        print("MW_REAL_OTP_RECEIVED|email=\(consumerEmail)|len=\(otpCode.count)")
        fflush(stdout)

        // Find the OTP input field (second textField on Auth Gate, or placeholder containing 验证码 / 6)
        var otpField = app.textFields.element(boundBy: 1)
        if !otpField.waitForExistence(timeout: 6) {
            let otpPred = NSPredicate(format: "placeholderValue CONTAINS[c] %@ OR label CONTAINS[c] %@", "验证码", "验证码")
            otpField = app.textFields.matching(otpPred).firstMatch
        }
        XCTAssertTrue(otpField.exists, "Step A: 6-digit OTP input field MUST appear after requesting OTP")
        XCTAssertTrue(
            typeOnRealIOSKeyboard(otpCode, into: otpField, clearFirst: true),
            "Step A: Must type real 6-digit OTP on iOS numeric keyboard"
        )
        markAndSnap("stepA_03_auth_otp_typed_on_keyboard", hold: 0.8)
        dismissKeyboardSafely()

        XCTAssertTrue(
            tapButton(containing: "登录", timeout: 15, settle: 2.0),
            "Step A: Tap 登录 to complete real Email OTP login"
        )

        let voiceOrb = findDockVoiceOrb(timeout: 30)
        XCTAssertTrue(voiceOrb.exists, "Step A: Clean 0-friend home MUST display #dockVoiceOrb")
        pause(1.0)
        markAndSnap("stepA_04_zero_friend_welcome_clean", hold: 1.0)

        let leakedDemoPackOnWelcome = anyVisibleTextContains("载入示范手帐")
        recordObservation("stepA_welcome_purity", [
            "consumerEmail": consumerEmail,
            "leakedDemoPackOnWelcome": leakedDemoPackOnWelcome,
            "dockVoiceOrbVisible": voiceOrb.exists && isOnScreen(voiceOrb.frame),
        ])
        XCTAssertFalse(leakedDemoPackOnWelcome, "Step A Purity: 0-friend Welcome MUST NOT expose '载入示范手帐'")

        // =====================================================================
        // STEP B: 0-Friend Cold-Start Multi-Person Voice Capture (`#dockVoiceOrb` Tap + Colloquial Clip 1: `阿哲` + `小鹿`)
        // =====================================================================
        XCTAssertTrue(tapElement(voiceOrb, label: "dockVoiceOrb_shortTap", settle: 0.65), "Step B: Physically tap #dockVoiceOrb")
        dismissSystemPermissionAlertsIfPresent()

        // Verify Quick Capture voice sheet opened with ZERO built-in sample chips
        let leakedVoiceSample = anyVisibleTextContains("示例：多人语音") || anyVisibleTextContains("示例：微信粘贴")
        recordObservation("stepB_capture_sheet_purity", ["leakedSampleChips": leakedVoiceSample])
        XCTAssertFalse(leakedVoiceSample, "Step B Purity: Quick Capture MUST NOT contain hardcoded 示例：多人语音 / 示例：微信粘贴")

        // If autoStartVoice didn't already arm recording, tap 开始录音
        if firstButton(containing: "开始录音", timeout: 0.8).exists {
            _ = tapButton(containing: "开始录音", timeout: 3, settle: 0.4)
            dismissSystemPermissionAlertsIfPresent()
        }

        let clip1Dur = startClipPlayback("clip_01", delayMs: 200)
        Thread.sleep(forTimeInterval: min(8.0, clip1Dur * 0.35))
        markAndSnap("stepB_01_clip1_live_waveform_8s", hold: 0.2)
        Thread.sleep(forTimeInterval: min(10.0, clip1Dur * 0.38))
        markAndSnap("stepB_02_clip1_live_waveform_18s", hold: 0.2)
        waitUntilClipPlaybackFinishes(timeout: 35.0)
        pause(0.65)

        // Physically tap 停止录音 first (exercising Stop -> Save native .m4a retention), then tap 记下来
        if firstButtonMatchingAny(["开始或停止语音录音转写", "结束录音", "停止录音"], timeout: 2.5).exists {
            _ = tapAnyButton(["开始或停止语音录音转写", "结束录音", "停止录音"], timeout: 5, settle: 0.9)
        }
        markAndSnap("stepB_03_clip1_stopped_voice_capsule_ready", hold: 0.6)

        XCTAssertTrue(
            tapAnyButton(["记下来", "智能落档", "存入"], timeout: 10, settle: 1.2),
            "Step B: Tap 记下来 to upload live BlackHole .m4a Clip 1 to Gemini backend"
        )
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "关闭快捷记录面板", timeout: 90),
            "Step B: Capture sheet MUST close once live Gemini ASR + pre-archive completes"
        )
        pause(1.8)
        markAndSnap("stepB_04_after_clip1_cold_start_landing", hold: 1.0)

        let azheVisibleOnHome = anyVisibleTextContains("阿哲")
        let xiaoluVisibleOnHome = anyVisibleTextContains("小鹿")

        // Inspect Directory & Inbox (`待确认分拣`) right after 0-friend cold-start multi-person speech!
        XCTAssertTrue(
            tapAnyButton(["全部人物名册", "人物名册"], timeout: 15, settle: 1.0),
            "Step B: Open Directory to inspect cold-start person creation & Inbox state"
        )
        markAndSnap("stepB_05_directory_after_clip1", hold: 0.85)

        let inboxBannerB = firstButton(containing: "待确认分拣", timeout: 2.5)
        let hadInboxAfterClip1 = inboxBannerB.exists && isOnScreen(inboxBannerB.frame)
        if hadInboxAfterClip1 {
            let preVisibleConfirmB = firstButtonMatchingAny(["新建人物并归档", "确认入档", "确认更新覆盖", "确认建档", "建档"], timeout: 0.8)
            if !(preVisibleConfirmB.exists && isOnScreen(preVisibleConfirmB.frame)) {
                _ = tapElement(inboxBannerB, label: "expand_inbox_after_clip1", settle: 0.85)
            }
            markAndSnap("stepB_06_inbox_expanded_after_clip1", hold: 0.85)
            // Confirm up to 4 pending new-person / fact confirm items if remaining in Inbox
            for idx in 0..<4 {
                let confirmBtn = firstButtonMatchingAny(["新建人物并归档", "确认入档", "确认更新覆盖", "确认建档", "建档"], timeout: 1.5)
                if confirmBtn.exists && isOnScreen(confirmBtn.frame) {
                    _ = tapElement(confirmBtn, label: "confirm_inbox_item_\(idx)", settle: 1.4)
                } else {
                    break
                }
            }
            markAndSnap("stepB_07_directory_after_inbox_resolve", hold: 0.75)
        }

        let azheInDir = anyVisibleTextContains("阿哲")
        let xiaoluInDir = anyVisibleTextContains("小鹿")
        recordObservation("stepB_cold_start_outcome", [
            "azheVisibleOnHome": azheVisibleOnHome,
            "xiaoluVisibleOnHome": xiaoluVisibleOnHome,
            "hadInboxAfterClip1": hadInboxAfterClip1,
            "azheInDirectory": azheInDir,
            "xiaoluInDirectory": xiaoluInDir,
        ])

        // Ensure both 小鹿 and 阿哲 exist so Step C can test single-friend & multi-friend routing cleanly
        for requiredFriend in ["小鹿", "阿哲"] {
            if !anyVisibleTextContains(requiredFriend) {
                recordObservation("stepB_missing_friend_fallback_create", ["missingFriend": requiredFriend])
                if tapButton(containing: "新添好友", timeout: 6, settle: 0.7) {
                    let nf = app.textFields.firstMatch
                    _ = typeOnRealIOSKeyboard(requiredFriend, into: nf, clearFirst: true)
                    dismissKeyboardSafely()
                    _ = tapAnyButton(["添入名册并建页", "创建"], timeout: 8, settle: 1.3)
                    _ = tapAnyButton(["全部人物名册", "人物名册"], timeout: 10, settle: 0.9)
                }
            }
        }

        // =====================================================================
        // STEP C: Navigate to `小鹿` & `阿哲` -> Long-Press Split-Arc Clip 2 + Continuous Hold Clip 3 + Voice Playback + Folio/Season/Moments/Dossier
        // =====================================================================
        // Select 小鹿 from Directory
        if !tapButton(containing: "小鹿", timeout: 8, settle: 1.1) {
            let xlStatic = firstStaticText(containing: "小鹿", timeout: 4)
            if xlStatic.exists {
                _ = tapElement(xlStatic, label: "select_xiaolu_static", settle: 1.1)
            }
        }
        if firstButtonMatchingAny(["关闭人物名册面板", "关闭名册"], timeout: 1.5).exists {
            _ = tapAnyButton(["关闭人物名册面板", "关闭名册"], timeout: 4, settle: 0.7)
        }
        markAndSnap("stepC_01_xiaolu_folio_initial", hold: 0.9)

        // Clip 2 (`小鹿` Dali trip + date self-correction "下周五，哦不对是下周六出发", 25.57s)
        // Physically long-press #dockVoiceOrb (>340ms) and slide UP (-96pt) to lock Hands-Free Split-Arc Stage!
        let orbForClip2 = findDockVoiceOrb(timeout: 12)
        XCTAssertTrue(orbForClip2.exists, "Step C: #dockVoiceOrb must be visible on 小鹿 Folio")
        let orbCenter2 = orbForClip2.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
        let slideUpTarget2 = orbCenter2.withOffset(CGVector(dx: 0, dy: -105))
        orbCenter2.press(forDuration: 0.62, thenDragTo: slideUpTarget2)
        pause(0.5)
        dismissSystemPermissionAlertsIfPresent()

        // Fallback via Quick Capture -> Split-Arc if drag landed during animation
        if !firstButton(containing: "智能识别分拣", timeout: 3.0).exists {
            if firstButton(containing: "多人自动分拣", timeout: 2.0).exists {
                _ = tapButton(containing: "多人自动分拣", timeout: 5, settle: 0.6)
            } else {
                orbCenter2.press(forDuration: 0.75, thenDragTo: slideUpTarget2)
                pause(0.5)
            }
        }
        XCTAssertTrue(
            firstButton(containing: "智能识别分拣", timeout: 8).exists,
            "Step C: Long-press + slide-up on #dockVoiceOrb MUST open Split-Arc Voice Stage (#voiceArcStage)"
        )

        let clip2Dur = startClipPlayback("clip_02", delayMs: 180)
        Thread.sleep(forTimeInterval: min(9.0, clip2Dur * 0.36))
        markAndSnap("stepC_02_clip2_split_arc_live_rms_9s", hold: 0.2)
        Thread.sleep(forTimeInterval: min(10.0, clip2Dur * 0.40))
        markAndSnap("stepC_03_clip2_split_arc_live_rms_19s", hold: 0.2)
        waitUntilClipPlaybackFinishes(timeout: 35.0)
        pause(0.6)

        // Route via Split-Arc button (`默认此人` for 小鹿 or `智能识别分拣`)
        if firstButton(containing: "默认此人", timeout: 1.5).exists {
            XCTAssertTrue(tapButton(containing: "默认此人", timeout: 6, settle: 1.2), "Step C: Submit Clip 2 via Split-Arc 默认此人（小鹿）")
        } else {
            XCTAssertTrue(tapButton(containing: "智能识别分拣", timeout: 6, settle: 1.2), "Step C: Submit Clip 2 via Split-Arc 智能识别分拣")
        }
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "取消本次录音", timeout: 75),
            "Step C: Split-Arc Voice Stage MUST close once Gemini ASR + extraction completes for Clip 2"
        )
        pause(1.8)
        markAndSnap("stepC_04_xiaolu_folio_after_clip2", hold: 1.0)

        // Test playing back the recorded voice capsule in 小鹿's journal slip!
        let voicePlayBtn = firstButtonMatchingAny(["播放语音", "播放原声", "播放", "0:"], timeout: 6)
        let playedVoiceCapsule = voicePlayBtn.exists && isOnScreen(voicePlayBtn.frame)
        if playedVoiceCapsule {
            _ = tapElement(voicePlayBtn, label: "play_voice_capsule", settle: 1.8)
            markAndSnap("stepC_05_xiaolu_voice_capsule_playing", hold: 0.6)
            _ = tapElement(voicePlayBtn, label: "pause_voice_capsule", settle: 0.5)
        }
        recordObservation("stepC_voice_capsule_player", ["foundAndPlayed": playedVoiceCapsule])

        scrollFeed(up: true)
        markAndSnap("stepC_06_xiaolu_folio_scrolled", hold: 0.85)
        scrollFeed(up: false)

        // Inspect 小鹿 Dossier (`人物档案`) & Date Self-Correction (`2027-01-09` Sat vs `2027-01-08` Fri)
        if tapButton(containing: "人物档案", timeout: 12, settle: 1.0) {
            markAndSnap("stepC_07_xiaolu_dossier_top", hold: 0.85)
            scrollFeed(up: true)
            markAndSnap("stepC_08_xiaolu_dossier_facts_and_dates", hold: 0.85)
            _ = tapAnyButton(["关闭人物档案面板", "关闭档案"], timeout: 8, settle: 0.75)
        }

        // Inspect 小鹿 Season (`拾光`)
        if tapButton(containing: "拾光", timeout: 10, settle: 0.95) {
            markAndSnap("stepC_09_xiaolu_season_gallery", hold: 0.85)
            _ = tapButton(containing: "纸页", timeout: 10, settle: 0.85)
        }

        // Navigate to 阿哲 and record Multi-Person Clip 3 (`阿哲` Jan 15 birthday + `陈默` Geisha coffee, 22.95s)
        // via CONTINUOUS PHYSICAL PRESS-AND-HOLD on #dockVoiceOrb!
        XCTAssertTrue(tapAnyButton(["全部人物名册", "人物名册"], timeout: 12, settle: 0.9), "Step C: Open Directory to switch to 阿哲")
        if !tapButton(containing: "阿哲", timeout: 8, settle: 1.1) {
            let azStatic = firstStaticText(containing: "阿哲", timeout: 4)
            if azStatic.exists {
                _ = tapElement(azStatic, label: "select_azhe_static", settle: 1.1)
            }
        }
        if firstButtonMatchingAny(["关闭人物名册面板", "关闭名册"], timeout: 1.5).exists {
            _ = tapAnyButton(["关闭人物名册面板", "关闭名册"], timeout: 4, settle: 0.7)
        }
        markAndSnap("stepC_10_azhe_folio_before_clip3", hold: 0.85)

        let orbForClip3 = findDockVoiceOrb(timeout: 12)
        XCTAssertTrue(orbForClip3.exists, "Step C: #dockVoiceOrb must be visible on 阿哲 Folio")
        let clip3Dur = startClipPlayback("clip_03", delayMs: 850)
        // Physically hold finger down on #dockVoiceOrb for the entire spoken utterance, then release!
        orbForClip3.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
            .press(forDuration: clip3Dur + 1.35)
        waitUntilClipPlaybackFinishes(timeout: 10.0)
        pause(0.8)

        let splitBtnAfterHold = firstButton(containing: "智能识别分拣", timeout: 1.5)
        let neededExplicitSplitTapOnRelease = splitBtnAfterHold.exists
            && isOnScreen(splitBtnAfterHold.frame)
            && splitBtnAfterHold.isEnabled
        if neededExplicitSplitTapOnRelease {
            markAndSnap("stepC_10b_clip3_hold_release_stage_state", hold: 0.4)
            _ = tapElement(splitBtnAfterHold, label: "智能识别分拣", settle: 1.2)
        }
        recordObservation("stepC_clip3_press_and_hold_release", [
            "autoSubmittedOnFingerRelease": !neededExplicitSplitTapOnRelease,
        ])
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "取消本次录音", timeout: 75),
            "Step C: Clip 3 multi-person Split-Arc capture MUST finish archiving"
        )
        pause(1.8)
        markAndSnap("stepC_11_azhe_folio_after_clip3", hold: 0.95)

        // Inspect 阿哲 Dossier (`人物档案`) for 公历 1月15日 birthday & film camera / vinyl facts
        if tapButton(containing: "人物档案", timeout: 12, settle: 1.0) {
            markAndSnap("stepC_12_azhe_dossier_top", hold: 0.85)
            scrollFeed(up: true)
            markAndSnap("stepC_13_azhe_dossier_birthday_and_facts", hold: 0.85)
            _ = tapAnyButton(["关闭人物档案面板", "关闭档案"], timeout: 8, settle: 0.75)
        }

        // Check Directory & Inbox for 3rd friend `陈默` from Clip 3
        if tapAnyButton(["全部人物名册", "人物名册"], timeout: 12, settle: 0.95) {
            markAndSnap("stepC_14_directory_after_clip3", hold: 0.8)
            let inboxBannerC = firstButton(containing: "待确认分拣", timeout: 2.0)
            if inboxBannerC.exists && isOnScreen(inboxBannerC.frame) {
                let preVisibleConfirmC = firstButtonMatchingAny(["新建人物并归档", "确认入档", "确认更新覆盖", "确认建档", "建档"], timeout: 0.8)
                if !(preVisibleConfirmC.exists && isOnScreen(preVisibleConfirmC.frame)) {
                    _ = tapElement(inboxBannerC, label: "expand_inbox_after_clip3", settle: 0.8)
                }
                markAndSnap("stepC_15_inbox_chenmo_after_clip3", hold: 0.85)
                for idx in 0..<4 {
                    let confirmItem = firstButtonMatchingAny(["新建人物并归档", "确认入档", "确认更新覆盖", "确认建档", "建档"], timeout: 1.8)
                    if confirmItem.exists && isOnScreen(confirmItem.frame) {
                        _ = tapElement(confirmItem, label: "confirm_clip3_inbox_\(idx)", settle: 1.4)
                    } else {
                        break
                    }
                }
                markAndSnap("stepC_15b_directory_chenmo_confirmed", hold: 0.75)
            }
            _ = tapAnyButton(["关闭人物名册面板", "关闭名册"], timeout: 8, settle: 0.75)
        }

        // Inspect Cross-Friend Moments (`友圈近况`)
        if tapButton(containing: "友圈近况", timeout: 12, settle: 1.0) {
            markAndSnap("stepC_16_moments_stream_top", hold: 0.85)
            scrollFeed(up: true)
            markAndSnap("stepC_17_moments_stream_scrolled", hold: 0.85)
            _ = tapButton(containing: "友圈近况", timeout: 10, settle: 0.8)
            _ = tapButton(containing: "纸页", timeout: 8, settle: 0.7)
        }

        // =====================================================================
        // STEP D: Silver Arrow (`银箭` · `周总监`) Voice Capture Clip 4 -> Fluted Veil, PIN `0000`, Zero Moments Leak
        // =====================================================================
        XCTAssertTrue(tapAnyButton(["全部人物名册", "人物名册"], timeout: 12, settle: 0.9), "Step D: Open Directory to create Silver person 周总监")
        XCTAssertTrue(tapButton(containing: "新添好友", timeout: 10, settle: 0.85), "Step D: Open + 新添好友 form")
        let zhouNameField = app.textFields.firstMatch
        XCTAssertTrue(typeOnRealIOSKeyboard("周总监", into: zhouNameField, clearFirst: true), "Step D: Enter 周总监")
        dismissKeyboardSafely()
        XCTAssertTrue(tapButton(containing: "银箭 · 边界", timeout: 10, settle: 0.6), "Step D: Select 银箭 · 边界 tier")
        XCTAssertTrue(tapAnyButton(["添入名册并建页", "创建"], timeout: 12, settle: 1.4), "Step D: Create Silver person 周总监")
        // Handle mandatory first-time Silver PIN setup if prompted immediately upon creating Silver person
        let earlyPinField = app.secureTextFields.firstMatch
        var silverPinPrompted = false
        if earlyPinField.waitForExistence(timeout: 2.0) {
            silverPinPrompted = true
            XCTAssertTrue(typeOnRealIOSKeyboard("0000", into: earlyPinField, clearFirst: true), "Step D: Set first-time Silver PIN 0000")
            dismissKeyboardSafely()
            _ = tapAnyButton(["设置并解锁", "确认设置", "验证解锁", "确认"], timeout: 6, settle: 1.0)
        }
        XCTAssertTrue(firstStaticText(containing: "周总监", timeout: 14).exists, "Step D: 周总监 Silver page MUST load")
        markAndSnap("stepD_01_zhou_silver_page", hold: 0.85)

        // Physically tap #dockVoiceOrb to record Clip 4 (`周总监` 11pm scope-flip & formal email trail, 23.55s)
        let orbForClip4 = findDockVoiceOrb(timeout: 12)
        XCTAssertTrue(tapElement(orbForClip4, label: "dockVoiceOrb_silver_clip4", settle: 0.65), "Step D: Tap #dockVoiceOrb on Silver page")
        _ = tapAnyButton(["锁定：周总监", "锁定当前人物"], timeout: 3, settle: 0.4)
        if !anyVisibleTextContains("正在录音") && firstButton(containing: "开始录音", timeout: 0.6).exists {
            _ = tapButton(containing: "开始录音", timeout: 3, settle: 0.4)
        }

        let clip4Dur = startClipPlayback("clip_04", delayMs: 200)
        Thread.sleep(forTimeInterval: min(10.0, clip4Dur * 0.45))
        markAndSnap("stepD_02_clip4_silver_voice_recording_10s", hold: 0.2)
        waitUntilClipPlaybackFinishes(timeout: 35.0)
        pause(0.6)

        if firstButtonMatchingAny(["开始或停止语音录音转写", "结束录音", "停止录音"], timeout: 2.0).exists {
            _ = tapAnyButton(["开始或停止语音录音转写", "结束录音", "停止录音"], timeout: 5, settle: 0.85)
        }
        XCTAssertTrue(
            tapAnyButton(["记下来", "智能落档", "存入"], timeout: 10, settle: 1.2),
            "Step D: Save Silver voice boundary log Clip 4"
        )
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "关闭快捷记录面板", timeout: 90),
            "Step D: Silver voice capture MUST complete Gemini ASR + boundary archiving"
        )
        pause(1.6)
        markAndSnap("stepD_03_zhou_silver_fluted_veiled", hold: 0.95)

        let hasVeilButton = firstButton(containing: "查看原文", timeout: 12).exists
        XCTAssertTrue(hasVeilButton, "Step D: Silver boundary record MUST render veiled behind Cult UI fluted glass (查看原文)")

        // Verify zero Silver leak in Season (`拾光`) and Moments (`友圈近况`)
        if tapButton(containing: "拾光", timeout: 10, settle: 0.85) {
            XCTAssertFalse(
                firstStaticText(containing: "正式邮件抄送", timeout: 2).exists,
                "Step D: Silver veiled content MUST NOT leak in 拾光"
            )
            markAndSnap("stepD_04_zhou_silver_season_veiled", hold: 0.75)
        }
        XCTAssertTrue(tapButton(containing: "友圈近况", timeout: 10, settle: 0.9), "Step D: Switch to 友圈近况 to verify Silver exclusion")
        let leakedSilverInMoments = firstStaticText(containing: "周总监", timeout: 2).exists
            || firstStaticText(containing: "正式邮件抄送", timeout: 1.5).exists
        markAndSnap("stepD_05_moments_zero_silver_leak", hold: 0.85)
        XCTAssertFalse(leakedSilverInMoments, "Step D: Silver person 周总监 MUST NOT leak into 友圈近况")
        _ = tapButton(containing: "友圈近况", timeout: 10, settle: 0.75)
        _ = tapButton(containing: "纸页", timeout: 10, settle: 0.8)

        // Tap 查看原文 -> mandatory first-time setup or PIN verify on Stealth Silver Vault `#mwPinModal` with PIN `0000`
        XCTAssertTrue(tapButton(containing: "查看原文", timeout: 12, settle: 0.95), "Step D: Tap 查看原文 on Silver card")
        let pinField = app.secureTextFields.firstMatch
        if pinField.waitForExistence(timeout: 4.5) {
            silverPinPrompted = true
            XCTAssertTrue(typeOnRealIOSKeyboard("0000", into: pinField, clearFirst: true), "Step D: Type PIN 0000 on iOS keyboard")
            dismissKeyboardSafely()
            XCTAssertTrue(
                tapAnyButton(["设置并解锁", "确认设置", "验证解锁", "解锁", "确认"], timeout: 8, settle: 1.0),
                "Step D: Confirm Stealth Silver Vault PIN 0000"
            )
        }
        recordObservation("stepD_silver_pin_gate", ["silverPinPrompted": silverPinPrompted])
        XCTAssertTrue(silverPinPrompted, "Step D Security: Silver Arrow MUST prompt for first-time PIN setup / unlock instead of unveiling with zero PIN!")
        markAndSnap("stepD_06_zhou_silver_unveiled_after_pin", hold: 1.0)

        // =====================================================================
        // STEP E: Cupid (`丘比特`) Global Circle Voice Dictation / Colloquial Clip 5 (`小鹿` & `阿哲` Hangout + Camera Return)
        // =====================================================================
        // Switch back to 小鹿 before opening Cupid so Gold/Global companion mode is active
        if tapAnyButton(["全部人物名册", "人物名册"], timeout: 10, settle: 0.85) {
            _ = tapButton(containing: "小鹿", timeout: 6, settle: 1.0)
            if firstButtonMatchingAny(["关闭人物名册面板", "关闭名册"], timeout: 1.5).exists {
                _ = tapAnyButton(["关闭人物名册面板", "关闭名册"], timeout: 4, settle: 0.6)
            }
        }

        XCTAssertTrue(
            tapAnyButton(["打开丘比特关系伴侣", "丘比特"], timeout: 14, settle: 1.1),
            "Step E: Open Cupid fullscreen companion"
        )
        markAndSnap("stepE_01_cupid_opened_person_scope", hold: 0.85)

        let leakedDemoInCupid = anyVisibleTextContains("满子") || anyVisibleTextContains("林晚") || anyVisibleTextContains("老周")
        recordObservation("stepE_cupid_purity", ["leakedHardcodedDemoNames": leakedDemoInCupid])

        // Switch to 🌐 全局友圈 so Cupid synthesizes across BOTH 小鹿 and 阿哲 (while excluding Silver 周总监!)
        if tapButton(containing: "全局友圈", timeout: 10, settle: 0.9) {
            markAndSnap("stepE_02_cupid_global_scope", hold: 0.8)
        }

        // Test Cupid voice dictation button (#btnCupidVoice: "语音提问" -> "结束语音提问" -> "正在转写语音")
        let cupidMicBtn = firstButtonMatchingAny(["语音提问", "语音输入", "按住说话", "开始语音"], timeout: 4.5)
        let cupidHasVoiceButton = cupidMicBtn.exists && isOnScreen(cupidMicBtn.frame)
        var cupidVoicePopulatedText = false

        let cupidInputPred = NSPredicate(format: "label CONTAINS[c] %@ OR placeholderValue CONTAINS[c] %@", "丘比特", "丘比特")
        let cupidInput = app.textViews.matching(cupidInputPred).firstMatch.exists
            ? app.textViews.matching(cupidInputPred).firstMatch
            : app.textViews.firstMatch

        if cupidHasVoiceButton {
            _ = tapElement(cupidMicBtn, label: "cupid_voice_start", settle: 0.5)
            dismissSystemPermissionAlertsIfPresent()
            let clip5Dur = startClipPlayback("clip_05", delayMs: 200)
            Thread.sleep(forTimeInterval: min(7.0, clip5Dur * 0.45))
            markAndSnap("stepE_03_clip5_cupid_voice_recording_7s", hold: 0.2)
            waitUntilClipPlaybackFinishes(timeout: 25.0)
            pause(0.6)
            // Tap mic stop button ("结束语音提问")
            let cupidMicStop = firstButtonMatchingAny(["结束语音提问", "停止语音", "完成语音", "语音提问"], timeout: 4)
            if cupidMicStop.exists {
                _ = tapElement(cupidMicStop, label: "cupid_voice_stop", settle: 1.2)
            }
            // Allow up to 45s for real backend Gemini ASR .m4a dictation transcription
            _ = waitForButtonToDisappear(containing: "正在转写语音", timeout: 45)
            let waitTranscribeDeadline = Date().addingTimeInterval(10.0)
            while Date() < waitTranscribeDeadline {
                let curVal = (cupidInput.value as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let ph = cupidInput.placeholderValue ?? ""
                if !curVal.isEmpty && curVal != ph && curVal.count >= 4 {
                    cupidVoicePopulatedText = true
                    break
                }
                Thread.sleep(forTimeInterval: 0.6)
            }
        }

        recordObservation("stepE_cupid_voice_ux", [
            "cupidHasVoiceButton": cupidHasVoiceButton,
            "cupidVoicePopulatedText": cupidVoicePopulatedText,
        ])

        if !cupidVoicePopulatedText {
            let clip5SpokenQuery = "诶丘比特，呃我下周想约小鹿和阿哲一块儿出来聚一下，顺便把那台胶片相机还给阿哲，你帮我想想吃什么、喝点啥，或者安排个什么地方待会儿比较合适呀？"
            XCTAssertTrue(
                typeOnRealIOSKeyboard(clip5SpokenQuery, into: cupidInput, clearFirst: true),
                "Step E: Enter Clip 5 colloquial query into Cupid composer"
            )
            dismissKeyboardSafely()
        }
        markAndSnap("stepE_04_cupid_clip5_query_ready", hold: 0.8)

        if firstButton(containing: "发送", timeout: 4).exists {
            XCTAssertTrue(tapButton(containing: "发送", timeout: 10, settle: 1.2), "Step E: Tap 发送 to stream live Gemini Cupid reply")
        }
        dismissKeyboardSafely()

        // Wait for live Gemini Cupid SSE streaming to complete (`停止生成` disappears)
        _ = firstButton(containing: "停止生成", timeout: 4)
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "停止生成", timeout: 75),
            "Step E: Live Gemini Cupid SSE reply MUST finish streaming cleanly"
        )
        pause(1.5)
        markAndSnap("stepE_05_cupid_live_gemini_reply_top", hold: 1.0)
        scrollFeed(up: true)
        markAndSnap("stepE_06_cupid_live_gemini_reply_bottom", hold: 1.0)

        // Check Citation Source Peek Drawer (`引用原件速览` via inline citation pill `👁️`, NOT bottom-left `+`!) & Right-Edge Material Drawer (`全库`)
        let citeBtn = firstButtonMatchingAny(["查看引用原件", "👁️", "👁", "查看引用", "引用原件", "[1]"], timeout: 4.0)
        if citeBtn.exists && isOnScreen(citeBtn.frame) {
            _ = tapElement(citeBtn, label: "open_cupid_citation_peek", settle: 0.9)
            markAndSnap("stepE_07_cupid_citation_peek_drawer", hold: 0.85)
            _ = tapAnyButton(["关闭引用预览", "关闭手帐抽屉", "关闭"], timeout: 5, settle: 0.6)
        }

        if tapAnyButton(["打开手帐抽屉", "全库"], timeout: 8, settle: 0.9) {
            markAndSnap("stepE_08_cupid_material_drawer", hold: 0.85)
            _ = tapAnyButton(["关闭手帐抽屉", "关闭"], timeout: 6, settle: 0.65)
        }
        XCTAssertTrue(tapButton(containing: "返回手帐", timeout: 12, settle: 0.95), "Step E: Close Cupid back to Journal")

        // Final Consumer Purity Visual Audit of Settings Panel
        if tapAnyButton(["设置与数据主权", "设置", "个人设置"], timeout: 12, settle: 0.95) {
            markAndSnap("stepE_09_settings_consumer_purity_top", hold: 0.85)
            scrollFeed(up: true)
            markAndSnap("stepE_10_settings_consumer_purity_bottom", hold: 0.85)
            _ = tapAnyButton(["关闭设置面板", "关闭设置"], timeout: 8, settle: 0.75)
        }
    }
}
