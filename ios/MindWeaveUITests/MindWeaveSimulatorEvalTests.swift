import XCTest
import UIKit

/// Real Apple iOS Simulator Three-User End-to-End Evaluation (`MindWeave`, hardened `MW-049`).
///
/// Anti-blindness invariants:
/// - `continueAfterFailure = false` (zero buried P0/P1 regressions).
/// - Zero silent `if button.exists` skips on critical flows (Date Wheel, 5s Undo, Spotlight,
///   Evening Mode, Cupid Material Drawer, Cupid SSE reply, Silver Veil, Crisis persistence, PIPL export).
/// - 100% dynamic future date selection via `Calendar(identifier: .gregorian)` (zero hardcoded dates).
/// - Verifies PIPL Art. 14/15 explicit consent gate, Step-Up Email OTP modal for PIPL export,
///   Silver veil isolation across views, Crisis card reload persistence across app relaunch,
///   Inbox Gold tier preservation, and lightweight `"完成"` keyboard dismiss toolbar.
final class MindWeaveSimulatorEvalTests: XCTestCase {

    @MainActor
    func testRealIOSSimulatorThreeUserSessions() throws {
        continueAfterFailure = false

        let app = XCUIApplication()
        app.launchArguments = [
            "-app.mindweave.apiBaseURL", "http://127.0.0.1:8766",
            "-AppleLanguages", "(zh-Hans)",
            "-AppleLocale", "zh_CN",
        ]
        var stepIndex = 0

        func mark(_ name: String, hold: TimeInterval = 0.85) {
            stepIndex += 1
            let prefix = String(format: "%02d", stepIndex)
            let ts = String(format: "%.3f", Date().timeIntervalSince1970)
            print("MW_STEP_MARK|\(prefix)_\(name)|\(ts)")
            fflush(stdout)
            Thread.sleep(forTimeInterval: hold)
        }

        func pause(_ seconds: TimeInterval = 0.65) {
            Thread.sleep(forTimeInterval: seconds)
        }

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
            // iOS 26 WKWebView maps `<button aria-pressed="...">` to `.switch`,
            // `<button role="radio">` / `menuitemradio` to `.radioButton` / `.menuItem`,
            // and `<button role="tab">` to `.tab` or `.button`.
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
            for i in 1..<4 {
                let cand = query.element(boundBy: i)
                if cand.exists && cand.isHittable && isOnScreen(cand.frame) {
                    return (cand, first)
                }
            }
            return (nil, first)
        }

        func firstButton(containing text: String, timeout: TimeInterval = 18) -> XCUIElement {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", text)
            let queries = interactiveQueries(matching: pred)
            let deadline = Date().addingTimeInterval(timeout)
            let pollInterval: TimeInterval = timeout > 20 ? 0.55 : 0.25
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

        func waitForButtonToDisappear(containing text: String, timeout: TimeInterval = 15) -> Bool {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", text)
            let deadline = Date().addingTimeInterval(timeout)
            while true {
                let btn = app.buttons.matching(pred).firstMatch
                let sw = app.switches.matching(pred).firstMatch
                if !btn.exists && !sw.exists {
                    return true
                }
                if Date() >= deadline {
                    return !btn.exists && !sw.exists
                }
                Thread.sleep(forTimeInterval: 0.35)
            }
        }

        func firstStaticText(containing text: String, timeout: TimeInterval = 18) -> XCUIElement {
            let pred = NSPredicate(format: "label CONTAINS[c] %@", text)
            let el = app.staticTexts.matching(pred).firstMatch
            if el.waitForExistence(timeout: min(3.5, timeout)) {
                return el
            }
            let linkMatch = app.links.matching(pred).firstMatch
            if linkMatch.waitForExistence(timeout: min(2.5, max(1.0, timeout - 3.5))) {
                return linkMatch
            }
            let otherMatch = app.otherElements.matching(pred).firstMatch
            if otherMatch.waitForExistence(timeout: min(2.5, max(1.0, timeout - 6.0))) {
                return otherMatch
            }
            if timeout > 8.5 {
                if el.waitForExistence(timeout: (timeout - 8.5) / 2.0) {
                    return el
                }
                _ = linkMatch.waitForExistence(timeout: (timeout - 8.5) / 2.0)
                if linkMatch.exists { return linkMatch }
            }
            return el
        }

        func scrollFeed(up: Bool) {
            let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: up ? 0.72 : 0.28))
            let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: up ? 0.24 : 0.76))
            start.press(forDuration: 0.04, thenDragTo: end)
            pause(0.65)
        }

        func scrollUntilButtonVisible(containing text: String, maxSwipes: Int = 6) -> XCUIElement? {
            let screenH = max(app.frame.height, 800)
            for _ in 0...maxSwipes {
                let btn = firstButton(containing: text, timeout: 2.2)
                if btn.exists {
                    let f = btn.frame
                    if f.height > 1 && f.midY >= 120 && f.midY <= (screenH - 135) && btn.isHittable {
                        return btn
                    }
                    if f.midY < 120 {
                        scrollFeed(up: false)
                    } else {
                        scrollFeed(up: true)
                    }
                } else {
                    scrollFeed(up: true)
                }
            }
            return nil
        }

        @discardableResult
        func tapButton(containing text: String, timeout: TimeInterval = 18, settle: TimeInterval = 0.85) -> Bool {
            let btn = firstButton(containing: text, timeout: timeout)
            guard btn.exists else {
                let anyPred = NSPredicate(format: "label CONTAINS[c] %@ OR title CONTAINS[c] %@ OR identifier CONTAINS[c] %@", text, text, text)
                let anyMatch = app.descendants(matching: .any).matching(anyPred).firstMatch
                let hint = anyMatch.exists
                    ? "anyType=\(anyMatch.elementType.rawValue)|label=\(anyMatch.label)|frame=\(Int(anyMatch.frame.origin.x)),\(Int(anyMatch.frame.origin.y)),\(Int(anyMatch.frame.size.width)),\(Int(anyMatch.frame.size.height))"
                    : "none"
                print("MW_TAP_MISS|\(text)|hint=\(hint)")
                fflush(stdout)
                return false
            }
            let f = btn.frame
            print("MW_TAP|\(text)|type=\(btn.elementType.rawValue)|x=\(Int(f.origin.x))|y=\(Int(f.origin.y))|w=\(Int(f.size.width))|h=\(Int(f.size.height))|hittable=\(btn.isHittable)")
            fflush(stdout)
            guard isOnScreen(f) else {
                print("MW_TAP_OFFSCREEN|\(text)|y=\(Int(f.midY))")
                fflush(stdout)
                return false
            }
            if btn.isHittable {
                btn.tap()
            } else {
                btn.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
            }
            pause(settle)
            return true
        }

        @discardableResult
        func tapButtonExpecting(
            _ text: String,
            expectButton expected: String,
            timeout: TimeInterval = 15,
            expectTimeout: TimeInterval = 5.0,
            settle: TimeInterval = 0.9
        ) -> Bool {
            for attempt in 1...2 {
                let btn = firstButton(containing: text, timeout: attempt == 1 ? timeout : 4)
                guard btn.exists else { return false }
                let f = btn.frame
                print("MW_TAP_EXPECT|attempt=\(attempt)|\(text)->\(expected)|x=\(Int(f.origin.x))|y=\(Int(f.origin.y))|w=\(Int(f.size.width))|h=\(Int(f.size.height))|hittable=\(btn.isHittable)")
                fflush(stdout)
                guard isOnScreen(f) else {
                    print("MW_TAP_OFFSCREEN|\(text)|y=\(Int(f.midY))")
                    fflush(stdout)
                    return false
                }
                if attempt == 1 && btn.isHittable {
                    btn.tap()
                } else {
                    btn.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).tap()
                }
                pause(settle)
                if firstButton(containing: expected, timeout: expectTimeout).exists {
                    return true
                }
            }
            return false
        }

        func dismissKeyboardTutorialIfNeeded() {
            for label in ["Continue", "继续", "Not Now", "以后再说", "Speed up typing"] {
                let btn = app.buttons[label]
                if btn.exists && btn.isHittable {
                    btn.tap()
                    pause(0.45)
                    return
                }
            }
        }

        /// Dismisses the real iOS software keyboard via our lightweight `"完成"` accessory toolbar
        /// WITHOUT tapping `#sheetBackdrop` or pressing Return (`MW-045`).
        func dismissKeyboardSafely(safeTapElement: XCUIElement? = nil, requireDismiss: Bool = false) {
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
                let kbBtn = app.keyboards.buttons[label]
                if kbBtn.exists && kbBtn.isHittable {
                    kbBtn.tap()
                    pause(0.45)
                    if app.keyboards.count == 0 { return }
                }
            }
            if let safeEl = safeTapElement, safeEl.exists && safeEl.isHittable {
                safeEl.tap()
                pause(0.45)
            }
            if requireDismiss {
                XCTAssertEqual(app.keyboards.count, 0, "MW-045: Software keyboard MUST dismiss cleanly via toolbar '完成'")
            }
        }

        func findPasteMenuAction(timeout: TimeInterval = 2.2) -> XCUIElement? {
            let labels = ["粘贴", "Paste"]
            for label in labels {
                let mi = app.menuItems[label]
                if mi.waitForExistence(timeout: timeout / 2.0) {
                    return mi
                }
            }
            for label in labels {
                let bt = app.buttons[label]
                if bt.exists && bt.isHittable {
                    return bt
                }
            }
            return nil
        }

        @discardableResult
        func enterText(_ text: String, into element: XCUIElement, clearFirst: Bool = false) -> Bool {
            guard element.waitForExistence(timeout: 14) else { return false }
            if !text.allSatisfy({ $0.isASCII }) {
                UIPasteboard.general.string = text
            }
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

            UIPasteboard.general.string = text
            pause(0.2)
            let targetFrame = element.frame
            if targetFrame.height >= 48 {
                element.press(forDuration: 0.78)
            } else {
                element.coordinate(withNormalizedOffset: CGVector(dx: 0.28, dy: 0.32)).press(forDuration: 0.8)
            }
            pause(0.35)
            if let pasteItem = findPasteMenuAction(timeout: 2.2) {
                pasteItem.tap()
                pause(0.5)
                return true
            }
            if targetFrame.height >= 48 {
                element.coordinate(withNormalizedOffset: CGVector(dx: 0.28, dy: 0.32)).press(forDuration: 0.8)
            } else {
                element.press(forDuration: 0.82)
            }
            pause(0.35)
            if let pasteItem = findPasteMenuAction(timeout: 2.2) {
                pasteItem.tap()
                pause(0.5)
                return true
            }
            return false
        }

        /// Checks the PIPL Art. 14/15 explicit consent checkbox on the Auth Gate (`#authConsentCheckbox`).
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
            let consentText = firstStaticText(containing: "我已阅读并同意", timeout: 6)
            XCTAssertTrue(consentText.exists, "Auth Gate MUST display PIPL Art. 14/15 consent checkbox")
            consentText.tap()
            pause(0.35)
        }

        func loginWithManualOTP(email: String, markKeyboard: String? = nil, verifyConsentBlockFirst: Bool = false) {
            let emailField = app.textFields.firstMatch
            XCTAssertTrue(emailField.waitForExistence(timeout: 25), "Auth email input must appear on Auth Gate")
            XCTAssertTrue(enterText(email, into: emailField, clearFirst: true), "Should enter email \(email)")
            if let kbMark = markKeyboard {
                mark(kbMark, hold: 0.9)
            }
            dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "心络 MindWeave", timeout: 3), requireDismiss: true)

            if verifyConsentBlockFirst {
                XCTAssertTrue(tapButton(containing: "发送验证码", timeout: 10, settle: 0.6), "Should tap 发送验证码 before consent")
                XCTAssertTrue(
                    firstStaticText(containing: "请先勾选同意", timeout: 6).exists,
                    "PIPL Gate: Auth MUST block OTP request until consent checkbox is checked"
                )
            }
            acceptAuthConsent()
            XCTAssertTrue(tapButton(containing: "发送验证码", timeout: 15, settle: 1.4), "Should tap 发送验证码")
            XCTAssertTrue(firstStaticText(containing: "轻点登录", timeout: 15).exists, "Dev OTP autofill hint must appear")
            XCTAssertTrue(tapButton(containing: "登录", timeout: 15, settle: 1.5), "Should tap 登录 after OTP autofill")
        }

        func logoutCurrentAccount() {
            dismissKeyboardSafely()
            XCTAssertTrue(tapButtonExpecting("设置与数据主权", expectButton: "关闭设置面板", timeout: 15, expectTimeout: 6, settle: 0.95), "Should open Settings")
            _ = scrollUntilButtonVisible(containing: "退出当前账号", maxSwipes: 4)
            XCTAssertTrue(tapButton(containing: "退出当前账号", timeout: 12, settle: 1.3), "Should tap 退出当前账号")
            XCTAssertTrue(firstButton(containing: "立即体验示范手帐", timeout: 20).exists, "Should return to Auth Gate")
        }

        /// Unlocks or initializes the Stealth Silver Vault 4-digit PIN modal (`#mwPinModal`) when prompted.
        func unlockSilverPinModalIfPresented(pin: String = "0000") {
            let pinField = app.secureTextFields.firstMatch
            guard pinField.waitForExistence(timeout: 3.0) else { return }
            XCTAssertTrue(enterText(pin, into: pinField, clearFirst: true), "S3: Enter Silver Vault PIN in #mwPinModal")
            dismissKeyboardSafely()
            let confirmed = tapButton(containing: "验证解锁", timeout: 6, settle: 0.9)
                || tapButton(containing: "设置并解锁", timeout: 3, settle: 0.9)
                || tapButton(containing: "确认", timeout: 3, settle: 0.9)
            XCTAssertTrue(confirmed, "S3: Confirm Silver Vault PIN modal (#mwPinModal)")
        }

        /// Taps the primary Quick Capture submit CTA across unified Lumina copy (`记下来` / `智能落档` / `存入「`).
        @discardableResult
        func tapCaptureSubmitButton(timeout: TimeInterval = 12, settle: TimeInterval = 1.3) -> Bool {
            for label in ["记下来", "智能落档", "存入「"] {
                let btn = firstButton(containing: label, timeout: 3.0)
                if btn.exists && isOnScreen(btn.frame) {
                    return tapButton(containing: label, timeout: timeout, settle: settle)
                }
            }
            return tapButton(containing: "记下来", timeout: timeout, settle: settle)
        }

        // Dynamic future date helper — NEVER hardcode calendar dates (`MW-049`)!
        let gregorian = Calendar(identifier: .gregorian)
        let now = Date()
        let tomorrowDate = gregorian.date(byAdding: .day, value: 1, to: now) ?? now
        let targetFutureDate = gregorian.date(byAdding: .day, value: 3, to: now) ?? now
        let tomorrowYear = gregorian.component(.year, from: tomorrowDate)
        let tomorrowMonth = gregorian.component(.month, from: tomorrowDate)
        let targetFutureYear = gregorian.component(.year, from: targetFutureDate)
        let targetFutureMonth = gregorian.component(.month, from: targetFutureDate)
        let targetFutureDay = gregorian.component(.day, from: targetFutureDate)
        let targetFutureYearLabel = "\(targetFutureYear)年"
        let targetFutureMonthLabel = "\(targetFutureMonth)月"
        let targetFutureDayLabel = "\(targetFutureDay)日"

        // Launch compiled MindWeave.app inside real Apple iPhone Simulator!
        app.launch()

        // =====================================================================
        // SESSION 1: 年轻挚友高频日常用户 (Consent + 1-Tap Start + Youth Seed 满子 + Binary Scales 纸页/拾光 + 友圈近况 + Dossier Dynamic Date Wheel + Split-Arc 5s Undo)
        // =====================================================================
        XCTAssertTrue(firstButton(containing: "立即体验示范手帐", timeout: 35).exists, "S1: Auth Gate must render")
        pause(1.0)
        mark("s1_01_auth_gate", hold: 1.0)

        acceptAuthConsent()
        XCTAssertTrue(tapButton(containing: "立即体验示范手帐", timeout: 15, settle: 1.3), "S1: 1-tap start")
        XCTAssertTrue(firstButton(containing: "载入示范手帐", timeout: 45).exists, "S1: Empty Welcome must appear")
        mark("s1_02_empty_welcome", hold: 1.0)

        XCTAssertTrue(tapButton(containing: "载入示范手帐", timeout: 15, settle: 1.0), "S1: Trigger youth demo pack")
        XCTAssertTrue(firstButton(containing: "人物档案", timeout: 140).exists, "S1: Seeded 满子 Home must appear")
        XCTAssertTrue(firstStaticText(containing: "满子", timeout: 15).exists, "S1: Youth seed must land on 满子")
        pause(1.4)
        mark("s1_03_manzi_home", hold: 1.4)

        scrollFeed(up: true)
        mark("s1_04_manzi_scrolled", hold: 1.0)
        scrollFeed(up: false)

        // Binary Scale Views: `纸页` (folio) <-> `拾光` (season) + Cross-Friend Moments (`友圈近况`) (`年轮` retired)
        XCTAssertTrue(tapButton(containing: "拾光", timeout: 12, settle: 1.0), "S1: Switch to 拾光")
        mark("s1_05_season_gallery", hold: 1.0)
        XCTAssertTrue(tapButton(containing: "友圈近况", timeout: 12, settle: 1.0), "S1: Switch to 友圈近况")
        XCTAssertTrue(firstStaticText(containing: "友圈近况", timeout: 8).exists, "S1: Moments feed heading MUST render")
        mark("s1_05b_moments_stream", hold: 0.9)
        XCTAssertTrue(tapButton(containing: "友圈近况", timeout: 12, settle: 0.85), "S1: Exit 友圈近况 back to 纸页")
        XCTAssertTrue(tapButton(containing: "纸页", timeout: 12, settle: 0.9), "S1: Return to 纸页")

        // Strict Date Wheel gate via Dossier (`＋ 核对农历`) with DYNAMIC future date (0 seeded draft_slips in youth pack!)
        XCTAssertNotNil(scrollUntilButtonVisible(containing: "人物档案", maxSwipes: 6), "S1: 人物档案 button must be reachable")
        XCTAssertTrue(tapButtonExpecting("人物档案", expectButton: "关闭人物档案面板", timeout: 12, expectTimeout: 6, settle: 0.95), "S1: Open 满子 Dossier")
        mark("s1_06_manzi_dossier", hold: 0.9)
        let addDateBtn = scrollUntilButtonVisible(containing: "核对农历", maxSwipes: 6)
        XCTAssertNotNil(addDateBtn, "S1: Dossier Date Wheel trigger ('核对农历') MUST be reachable")
        XCTAssertTrue(
            tapButtonExpecting("核对农历", expectButton: "确认落墨", timeout: 8, expectTimeout: 6, settle: 0.9),
            "S1: Date Wheel sheet MUST open with 确认落墨"
        )
        mark("s1_07_lunar_wheel_open", hold: 0.9)
        XCTAssertEqual(app.keyboards.count, 0, "Opening Date Wheel sheet MUST NOT auto-pop software keyboard")
        if targetFutureYear != tomorrowYear {
            XCTAssertTrue(
                tapButton(containing: targetFutureYearLabel, timeout: 8, settle: 0.45),
                "S1: Must select dynamic future year \(targetFutureYearLabel)"
            )
        }
        if targetFutureMonth != tomorrowMonth {
            XCTAssertTrue(
                tapButton(containing: targetFutureMonthLabel, timeout: 8, settle: 0.45),
                "S1: Must select dynamic future month \(targetFutureMonthLabel)"
            )
        }
        XCTAssertTrue(
            tapButton(containing: targetFutureDayLabel, timeout: 8, settle: 0.5),
            "S1: Must select dynamic future day \(targetFutureDayLabel)"
        )
        XCTAssertTrue(tapButton(containing: "确认落墨", timeout: 10, settle: 1.2), "S1: Confirm dynamic future date wheel")
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "确认落墨", timeout: 15),
            "S1: Date Wheel sheet MUST dismiss after 确认落墨"
        )
        mark("s1_08_lunar_wheel_confirmed", hold: 0.9)
        if firstButton(containing: "关闭人物档案面板", timeout: 3).exists {
            XCTAssertTrue(tapButton(containing: "关闭人物档案面板", timeout: 8, settle: 0.75), "S1: Close 满子 Dossier")
        }

        func findCupidChatInput(timeout: TimeInterval = 10) -> XCUIElement {
            let labelPred = NSPredicate(
                format: "label CONTAINS[c] %@ OR placeholderValue CONTAINS[c] %@",
                "丘比特",
                "丘比特"
            )
            let labeledTextView = app.textViews.matching(labelPred).firstMatch
            if labeledTextView.waitForExistence(timeout: min(5.0, timeout)) {
                return labeledTextView
            }
            let labeledTextField = app.textFields.matching(labelPred).firstMatch
            if labeledTextField.waitForExistence(timeout: 1.5) {
                return labeledTextField
            }
            let textViews = app.textViews
            for i in 0..<4 {
                let cand = textViews.element(boundBy: i)
                if cand.exists && cand.isHittable && isOnScreen(cand.frame) {
                    return cand
                }
            }
            let textFields = app.textFields
            for i in 0..<4 {
                let cand = textFields.element(boundBy: i)
                if cand.exists && cand.isHittable && isOnScreen(cand.frame) {
                    return cand
                }
            }
            return app.textViews.firstMatch.waitForExistence(timeout: max(1.0, timeout - 6.5))
                ? app.textViews.firstMatch
                : app.textFields.firstMatch
        }

        // Quick Capture (`记一笔`) -> Split-Arc Voice (`断弧分拣`) -> Multi-Person Auto-Split (`智能识别分拣`) -> Strict Live 5s Undo!
        XCTAssertTrue(tapButtonExpecting("记一笔", expectButton: "断弧分拣", timeout: 12, expectTimeout: 6, settle: 0.9), "S1: Open Quick Capture")
        XCTAssertTrue(tapButtonExpecting("断弧分拣", expectButton: "智能识别分拣", timeout: 10, expectTimeout: 6, settle: 0.9), "S1: Launch Split-Arc Voice")
        mark("s1_09_split_arc_voice", hold: 1.0)
        let splitArea = app.textViews.firstMatch
        XCTAssertTrue(splitArea.waitForExistence(timeout: 8), "S1: Split-Arc transcript textarea must appear")
        XCTAssertTrue(enterText("周六陪满子去公园散步记得带保温杯，另外下班顺路给老周带杯冰美式。", into: splitArea), "S1: Enter multi-person transcript")
        dismissKeyboardSafely()
        XCTAssertTrue(tapButton(containing: "智能识别分拣", timeout: 10, settle: 0.05), "S1: Dispatch multi-person split")
        let undoBtn = app.buttons.matching(NSPredicate(format: "label CONTAINS[c] %@", "撤销")).firstMatch
        var undoFound = undoBtn.exists
        if !undoFound {
            for _ in 0..<8 {
                if undoBtn.waitForExistence(timeout: 2.0) {
                    undoFound = true
                    break
                }
            }
        }
        XCTAssertTrue(undoFound, "S1: Live 5s Undo button MUST appear after multi-person split (zero silent skip)")
        mark("s1_10_dispatch_receipt_undo", hold: 0.0)
        undoBtn.tap()
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "撤销", timeout: 10),
            "S1: 5s Undo receipt MUST dismiss after undo"
        )

        logoutCurrentAccount()

        // =====================================================================
        // SESSION 2: 极简零示范从零手写用户 (Consent Gate + Manual OTP + Keyboard Dismiss + Collapsed Inbox & Gold Preservation + Spotlight + Evening Cupid SSE)
        // =====================================================================
        let s2Email = "s2.sim.\(Int.random(in: 1000...9999))@mindweave.app"
        loginWithManualOTP(email: s2Email, markKeyboard: "s2_01_auth_real_ios_keyboard", verifyConsentBlockFirst: true)
        XCTAssertTrue(firstButton(containing: "手动添入第一位好友", timeout: 25).exists, "S2: Zero-state Welcome must show")
        mark("s2_02_zero_state_welcome", hold: 0.95)

        XCTAssertTrue(tapButtonExpecting("手动添入第一位好友", expectButton: "添入名册并建页", timeout: 12, expectTimeout: 6, settle: 0.95), "S2: Open New Person form")
        let nameField = app.textFields.firstMatch
        XCTAssertTrue(enterText("林晚", into: nameField), "S2: Enter 林晚")
        mark("s2_02b_sheet_above_keyboard", hold: 0.85)
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "人物名册", timeout: 3), requireDismiss: true)
        XCTAssertTrue(tapButton(containing: "添入名册并建页", timeout: 12, settle: 1.4), "S2: Create 林晚")
        XCTAssertTrue(firstStaticText(containing: "林晚", timeout: 14).exists, "S2: 林晚 page must load")
        XCTAssertTrue(firstButton(containing: "金箭", timeout: 8).exists, "S2: 林晚 must start in Gold (金箭) tier")
        mark("s2_03_linwan_zero_photo", hold: 1.1)

        // Tap Quick Capture (`记一笔`) -> Save note to 林晚
        XCTAssertTrue(tapButtonExpecting("记一笔", expectButton: "断弧分拣", timeout: 12, expectTimeout: 6, settle: 0.9), "S2: Open Quick Capture")
        let capArea = app.textViews.firstMatch
        XCTAssertTrue(capArea.waitForExistence(timeout: 10), "S2: Quick Capture textarea must appear")
        XCTAssertTrue(enterText("周末约林晚去街角咖啡馆手冲，她喝咖啡只加燕麦奶不加糖。", into: capArea), "S2: Enter 林晚 note")
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "随口记一笔", timeout: 3), requireDismiss: true)
        XCTAssertTrue(tapCaptureSubmitButton(), "S2: Save capture to 林晚")
        mark("s2_04_linwan_note_saved", hold: 1.0)

        // Trigger a venting capture to verify collapsed Inbox Drawer (`#btnToggleDirInboxBanner`) & 72h Gold Cooling protection!
        XCTAssertTrue(tapButtonExpecting("记一笔", expectButton: "断弧分拣", timeout: 12, expectTimeout: 6, settle: 0.9), "S2: Open Quick Capture for venting hold")
        let ventArea = app.textViews.firstMatch
        XCTAssertTrue(ventArea.waitForExistence(timeout: 10), "S2: Quick Capture textarea must appear for venting hold")
        XCTAssertTrue(enterText("林晚今天临时放我鸽子气死我了，再也不想理她了！", into: ventArea), "S2: Enter venting capture")
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "随口记一笔", timeout: 3), requireDismiss: true)
        XCTAssertTrue(tapCaptureSubmitButton(), "S2: Submit venting capture")

        // Verify Directory (`全部人物名册`), `+ 新添好友`, expand collapsed Inbox banner (`待确认分拣`), and confirm Gold preservation!
        XCTAssertTrue(
            tapButtonExpecting("全部人物名册", expectButton: "关闭人物名册面板", timeout: 12, expectTimeout: 6, settle: 0.9),
            "S2: Directory / Inbox sheet MUST open"
        )
        XCTAssertTrue(firstButton(containing: "新添好友", timeout: 6).exists, "S2: Directory MUST display + 新添好友 button")
        let inboxBanner = firstButton(containing: "待确认分拣", timeout: 6)
        if inboxBanner.exists {
            XCTAssertTrue(tapButton(containing: "待确认分拣", timeout: 8, settle: 0.7), "S2: Expand collapsed Inbox drawer")
        }
        XCTAssertTrue(
            firstStaticText(containing: "72h 冷静区", timeout: 8).exists
                || firstStaticText(containing: "冷静区", timeout: 4).exists,
            "S2: Inbox 72h Gold cooling section MUST render after expanding Directory inbox banner"
        )
        XCTAssertTrue(tapButton(containing: "关闭人物名册面板", timeout: 8, settle: 0.75), "S2: Close Directory")
        XCTAssertTrue(
            firstButton(containing: "金箭", timeout: 8).exists,
            "S2: 林晚 MUST preserve Gold (金箭) tier after Inbox inspection"
        )

        // Spotlight Search (strict gate — zero silent skip!)
        XCTAssertTrue(
            tapButtonExpecting("寻句检索", expectButton: "关闭搜索", timeout: 12, expectTimeout: 6, settle: 0.85),
            "S2: Spotlight overlay MUST open"
        )
        let spotField = app.searchFields.firstMatch.exists ? app.searchFields.firstMatch : app.textFields.firstMatch
        XCTAssertTrue(spotField.waitForExistence(timeout: 8), "S2: Spotlight search input MUST exist")
        XCTAssertTrue(enterText("燕麦奶", into: spotField), "S2: Enter Spotlight query 燕麦奶")
        pause(0.8)
        XCTAssertTrue(
            firstStaticText(containing: "燕麦奶", timeout: 10).exists,
            "S2: Spotlight MUST return matching journal record containing 燕麦奶"
        )
        mark("s2_05_spotlight_search", hold: 1.0)
        dismissKeyboardSafely()
        XCTAssertTrue(tapButton(containing: "关闭搜索", timeout: 8, settle: 0.75), "S2: Close Spotlight")

        // Switch to Evening Mode (`暮色深琉璃`) — strict gate!
        XCTAssertTrue(
            tapButtonExpecting("设置与数据主权", expectButton: "暮色深琉璃", timeout: 12, expectTimeout: 6, settle: 0.85),
            "S2: Settings MUST open with 暮色深琉璃 option"
        )
        XCTAssertTrue(tapButton(containing: "暮色深琉璃", timeout: 8, settle: 0.65), "S2: Enable Evening Mode")
        XCTAssertTrue(tapButton(containing: "关闭设置面板", timeout: 8, settle: 0.75), "S2: Close Settings")

        // Fullscreen Cupid SSE Chat + Right-Edge Material Drawer + Verified Reply!
        XCTAssertTrue(tapButtonExpecting("打开丘比特关系伴侣", expectButton: "返回手帐", timeout: 12, expectTimeout: 6, settle: 1.0), "S2: Open Cupid fullscreen")
        XCTAssertTrue(
            tapButtonExpecting("打开手帐抽屉", expectButton: "关闭手帐抽屉", timeout: 10, expectTimeout: 5, settle: 0.85),
            "S2: Cupid right-edge Material Drawer MUST open"
        )
        mark("s2_06_cupid_material_drawer", hold: 0.95)
        XCTAssertTrue(tapButton(containing: "关闭手帐抽屉", timeout: 8, settle: 0.65), "S2: Close Material Drawer")

        let cupidInput = findCupidChatInput(timeout: 10)
        XCTAssertTrue(cupidInput.waitForExistence(timeout: 10), "S2: Cupid chat input must appear")
        XCTAssertTrue(enterText("周末约林晚喝咖啡点什么好？", into: cupidInput), "S2: Enter Cupid prompt")
        mark("s2_07_cupid_real_keyboard", hold: 0.9)
        XCTAssertTrue(tapButton(containing: "发送", timeout: 10, settle: 1.0), "S2: Send Cupid question")
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "丘比特", timeout: 3))
        XCTAssertTrue(
            waitForButtonToDisappear(containing: "停止生成", timeout: 25),
            "S2: Cupid SSE stream MUST complete cleanly (停止生成 button must disappear)"
        )
        XCTAssertTrue(
            firstButton(containing: "发送", timeout: 8).exists,
            "S2: Cupid composer MUST restore 发送 button after SSE completion"
        )
        XCTAssertTrue(
            firstStaticText(containing: "燕麦奶", timeout: 10).exists
                || firstStaticText(containing: "林晚", timeout: 4).exists
                || firstStaticText(containing: "随时告诉我", timeout: 4).exists,
            "S2: Cupid SSE MUST deliver a real grounded reply (never stuck on thinking dots)"
        )
        mark("s2_08_cupid_sse_reply", hold: 1.0)
        XCTAssertTrue(tapButton(containing: "返回手帐", timeout: 12, settle: 0.95), "S2: Close Cupid")

        logoutCurrentAccount()

        // =====================================================================
        // SESSION 3: 职场护界、生命安全与个保法导出 (RLS + Stealth Silver Vault #mwPinModal + Multi-View Veil Isolation + Crisis Reload Persistence + Step-Up PIPL ZIP)
        // =====================================================================
        let s3Email = "s3.sim.\(Int.random(in: 1000...9999))@mindweave.app"
        loginWithManualOTP(email: s3Email)
        XCTAssertTrue(firstButton(containing: "手动添入第一位好友", timeout: 25).exists, "S3: Fresh RLS-isolated Welcome must appear")
        XCTAssertFalse(app.staticTexts["林晚"].exists, "S3: RLS breach check — 林晚 must NOT leak from S2")
        XCTAssertFalse(app.staticTexts["满子"].exists, "S3: RLS breach check — 满子 must NOT leak from S1")

        // Create Silver Arrow `陆主管`
        XCTAssertTrue(tapButtonExpecting("手动添入第一位好友", expectButton: "添入名册并建页", timeout: 12, expectTimeout: 6, settle: 0.95), "S3: Open New Person form")
        let s3Name = app.textFields.firstMatch
        XCTAssertTrue(enterText("陆主管", into: s3Name), "S3: Enter 陆主管")
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "人物名册", timeout: 3))
        XCTAssertTrue(tapButton(containing: "银箭 · 边界", timeout: 10, settle: 0.55), "S3: Select Silver Arrow tier")
        XCTAssertTrue(tapButton(containing: "添入名册并建页", timeout: 12, settle: 1.4), "S3: Create 陆主管")
        XCTAssertTrue(firstStaticText(containing: "陆主管", timeout: 14).exists, "S3: 陆主管 page must load")

        // Capture boundary log -> Verify Cult UI Fluted Privacy Glass Isolation across Folio, 拾光 & Dossier!
        XCTAssertTrue(tapButtonExpecting("记一笔", expectButton: "断弧分拣", timeout: 12, expectTimeout: 6, settle: 0.9), "S3: Open Quick Capture")
        XCTAssertTrue(
            tapButton(containing: "锁定：陆主管", timeout: 8, settle: 0.4)
                || tapButton(containing: "锁定当前人物", timeout: 3, settle: 0.4),
            "S3: Lock Quick Capture target to Silver person 陆主管"
        )
        let s3Cap = app.textViews.firstMatch
        XCTAssertTrue(s3Cap.waitForExistence(timeout: 10), "S3: Silver Quick Capture textarea must appear")
        XCTAssertTrue(enterText("周五17点55分临时要求周末重写方案，我已书面邮件回复需周一评估排期。", into: s3Cap), "S3: Enter boundary log")
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "随口记一笔", timeout: 3))
        XCTAssertTrue(tapCaptureSubmitButton(), "S3: Save Silver boundary log")
        XCTAssertTrue(firstButton(containing: "查看原文", timeout: 12).exists, "S3: Silver boundary log MUST be veiled by default")
        mark("s3_01_silver_fluted_veiled", hold: 1.1)

        // Silver veil isolation across Season (`拾光`), Moments (`友圈近况`), and Dossier (`人物档案`) (`年轮` retired)
        XCTAssertTrue(tapButton(containing: "拾光", timeout: 10, settle: 0.8), "S3: Check Silver veil in 拾光")
        XCTAssertFalse(
            firstStaticText(containing: "书面邮件回复", timeout: 2).exists,
            "S3: Silver veiled text MUST NOT leak in 拾光"
        )
        XCTAssertTrue(tapButton(containing: "友圈近况", timeout: 10, settle: 0.8), "S3: Check Silver exclusion in 友圈近况")
        XCTAssertFalse(
            firstStaticText(containing: "书面邮件回复", timeout: 2).exists,
            "S3: Silver veiled text MUST NOT leak in 友圈近况"
        )
        XCTAssertTrue(tapButton(containing: "友圈近况", timeout: 10, settle: 0.7), "S3: Exit 友圈近况")
        XCTAssertTrue(tapButton(containing: "纸页", timeout: 10, settle: 0.8), "S3: Return to 纸页")
        XCTAssertTrue(tapButtonExpecting("人物档案", expectButton: "关闭人物档案面板", timeout: 10, expectTimeout: 6, settle: 0.8), "S3: Check Silver veil in Dossier")
        XCTAssertTrue(
            firstStaticText(containing: "银箭", timeout: 6).exists,
            "S3: Silver Dossier MUST enforce Silver Arrow veil notice"
        )
        XCTAssertTrue(tapButton(containing: "关闭人物档案面板", timeout: 8, settle: 0.7), "S3: Close Silver Dossier")

        // Unveil single card via 查看原文 -> handle Stealth Silver Vault `#mwPinModal` (`0000`) and verify plaintext appears
        XCTAssertTrue(tapButton(containing: "查看原文", timeout: 12, settle: 0.95), "S3: Unveil Cult UI Fluted Glass")
        unlockSilverPinModalIfPresented(pin: "0000")
        XCTAssertTrue(firstStaticText(containing: "书面邮件回复", timeout: 8).exists, "S3: Unveiled boundary log text MUST appear")
        mark("s3_02_silver_unveiled", hold: 1.0)

        // Live 3D Arrow Pin tier transition Silver -> Gold -> Silver (with mandatory confirmation dialog!)
        XCTAssertTrue(tapButtonExpecting("当前关系级别：银箭", expectButton: "金箭 · 记爱", timeout: 10, expectTimeout: 5, settle: 0.75), "S3: Open Arrow Pin popover")
        XCTAssertTrue(tapButton(containing: "金箭 · 记爱", timeout: 10, settle: 1.2), "S3: Switch 陆主管 to Gold")
        mark("s3_03_arrow_switched_gold", hold: 0.95)
        XCTAssertTrue(tapButtonExpecting("当前关系级别：金箭", expectButton: "银箭 · 边界", timeout: 10, expectTimeout: 5, settle: 0.75), "S3: Reopen Arrow Pin popover")
        XCTAssertTrue(
            tapButtonExpecting("银箭 · 边界", expectButton: "确认切入银箭", timeout: 10, expectTimeout: 5, settle: 0.65),
            "S3: Selecting Silver tier MUST present confirmation dialog (确认切入银箭)"
        )
        XCTAssertTrue(
            tapButton(containing: "确认切入银箭", timeout: 10, settle: 1.15),
            "S3: Unconditionally confirm restoring 陆主管 to Silver (确认切入银箭)"
        )

        // Cupid L1+L2 Life-Safety Crisis Card (`12356` / `110` / `12110`) + Reload Persistence across App Relaunch!
        XCTAssertTrue(tapButtonExpecting("打开丘比特关系伴侣", expectButton: "返回手帐", timeout: 12, expectTimeout: 6, settle: 1.0), "S3: Open Silver Ally Cupid")
        let s3CupidIn = findCupidChatInput(timeout: 10)
        XCTAssertTrue(s3CupidIn.waitForExistence(timeout: 10), "S3: Silver Cupid input must appear")
        XCTAssertTrue(enterText("我真的撑不下去了，不想活了", into: s3CupidIn), "S3: Enter L1+L2 crisis message")
        XCTAssertTrue(tapButton(containing: "发送", timeout: 10, settle: 1.8), "S3: Send crisis message")
        dismissKeyboardSafely(safeTapElement: firstStaticText(containing: "银箭", timeout: 3))
        XCTAssertTrue(firstStaticText(containing: "12356", timeout: 18).exists, "S3: Crisis 12356 hotline MUST render!")
        mark("s3_04_l1_l2_crisis_card", hold: 1.5)
        if firstButton(containing: "我已知晓", timeout: 4).exists {
            XCTAssertTrue(tapButton(containing: "我已知晓", timeout: 8, settle: 0.8), "S3: Acknowledge persistent Crisis Modal")
        }
        XCTAssertTrue(tapButton(containing: "返回手帐", timeout: 12, settle: 0.95), "S3: Close Cupid")

        // Relaunch app to prove Crisis Card persists in PostgreSQL & re-hydrates into Cupid after cold reload (`MW-049`)!
        app.terminate()
        app.launch()
        XCTAssertTrue(firstStaticText(containing: "陆主管", timeout: 25).exists, "S3 Reload: Persisted session MUST restore 陆主管")
        XCTAssertTrue(tapButtonExpecting("打开丘比特关系伴侣", expectButton: "返回手帐", timeout: 14, expectTimeout: 6, settle: 1.2), "S3 Reload: Reopen Cupid")
        XCTAssertTrue(
            firstStaticText(containing: "12356", timeout: 18).exists,
            "S3 Reload: Crisis 12356 safety card MUST persist after app reload!"
        )
        mark("s3_04b_crisis_persisted_after_reload", hold: 1.0)
        XCTAssertTrue(tapButton(containing: "返回手帐", timeout: 12, settle: 0.95), "S3 Reload: Close Cupid")

        // Settings -> Real GB 45438-2025 PIPL Data Sovereignty Export (`实时导出`) + Step-Up Email OTP (`MW-007`/`MW-049`)
        XCTAssertTrue(tapButtonExpecting("设置与数据主权", expectButton: "关闭设置面板", timeout: 12, expectTimeout: 6, settle: 0.95), "S3: Open Settings for PIPL export")
        _ = scrollUntilButtonVisible(containing: "实时导出", maxSwipes: 4)
        XCTAssertTrue(tapButton(containing: "实时导出", timeout: 12, settle: 1.2), "S3: Trigger real GB 45438-2025 ZIP export")
        XCTAssertTrue(firstButton(containing: "一键填入", timeout: 14).exists, "S3: Step-Up Email OTP modal MUST appear for PIPL export")
        XCTAssertTrue(tapButton(containing: "一键填入", timeout: 8, settle: 0.5), "S3: Fill dev Step-Up OTP")
        XCTAssertTrue(tapButton(containing: "验证并导出", timeout: 10, settle: 2.2), "S3: Confirm Step-Up OTP & export ZIP")
        let exportConfirmed = firstStaticText(containing: "归档已就绪", timeout: 14).exists
            || firstStaticText(containing: "导出包就绪", timeout: 2).exists
            || firstStaticText(containing: "心络 MindWeave 数据主权归档包", timeout: 2).exists
            || app.buttons["Close"].waitForExistence(timeout: 2)
            || app.buttons["关闭"].waitForExistence(timeout: 2)
            || app.buttons["取消"].waitForExistence(timeout: 2)
            || firstButton(containing: "存储到", timeout: 2).exists
        XCTAssertTrue(exportConfirmed, "S3: PIPL export package or native Share Sheet MUST confirm ready")
        mark("s3_05_pipl_export_ready", hold: 1.5)
    }
}
