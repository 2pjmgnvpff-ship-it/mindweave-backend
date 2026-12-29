import Network
import os
import SwiftUI
import UIKit
import WebKit

/// Named JavaScript-to-Swift bridge channels matching `web/scripts/native-bridge.js`.
private enum BridgeChannel: String, CaseIterable {
    case haptic = "mwHaptic"
    case share = "mwShare"
    case clipboard = "mwClipboard"
    case audio = "mwAudio"
    case speech = "mwSpeech"
    case biometrics = "mwBiometrics"
    case nativeUI = "mwNativeUI"
    case auth = "mwAuth"
    case edgePrearchive = "mwEdgePrearchive"
    #if DEBUG
    case config = "mwConfig"
    #endif
}

/// Clean public-API `WKWebView` subclass providing a lightweight porcelain `"完成"` keyboard dismiss
/// toolbar (closing the real-iPhone multiline `<textarea>` / numeric OTP keyboard trap without
/// breaking WebKit scroll physics — `MW-045`) and enforcing UIKit's unique `scrollsToTop` rule so
/// `statusBarTapProxy` reliably receives status-bar taps, with ZERO private ObjC swizzling.
@MainActor
private final class MindWeaveWKWebView: WKWebView {
    private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "WebView")
    weak var uniqueStatusBarScrollView: UIScrollView?

    private lazy var dismissAccessoryToolbar: UIToolbar = {
        let toolbar = UIToolbar(frame: CGRect(x: 0, y: 0, width: 320, height: 40))
        toolbar.autoresizingMask = [.flexibleWidth]
        toolbar.barStyle = .default
        toolbar.isTranslucent = true
        let flex = UIBarButtonItem(barButtonSystemItem: .flexibleSpace, target: nil, action: nil)
        let doneButton = UIBarButtonItem(
            title: "完成",
            style: .done,
            target: self,
            action: #selector(handleKeyboardDoneTapped)
        )
        doneButton.accessibilityLabel = "完成"
        doneButton.accessibilityIdentifier = "mindweave.keyboardDone"
        toolbar.items = [flex, doneButton]
        toolbar.sizeToFit()
        return toolbar
    }()

    override var inputAccessoryView: UIView? {
        dismissAccessoryToolbar
    }

    override var inputAssistantItem: UITextInputAssistantItem {
        let item = super.inputAssistantItem
        item.leadingBarButtonGroups = []
        item.trailingBarButtonGroups = []
        return item
    }

    @objc private func handleKeyboardDoneTapped() {
        NativeHaptics.shared.trigger("porcelainTick")
        evaluateJavaScript(
            "if (document.activeElement && typeof document.activeElement.blur === 'function') { document.activeElement.blur(); }"
        ) { _, error in
            if let error {
                let nsErr = error as NSError
                Self.logger.error(
                    "evaluateJavaScript(keyboardDoneBlur) failed: domain=\(nsErr.domain, privacy: .public) code=\(nsErr.code, privacy: .public) desc=\(nsErr.localizedDescription, privacy: .public)"
                )
            }
        }
        endEditing(true)
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        enforceUniqueStatusBarScrollProxy()
    }

    /// Recursively ensures `uniqueStatusBarScrollView` is the SOLE `UIScrollView` with
    /// `scrollsToTop == true` inside this `WKWebView` (preventing internal `WKChildScrollView`s
    /// from triggering UIKit's mutual-exclusion rule and silencing status-bar taps — `MW-045`).
    func enforceUniqueStatusBarScrollProxy() {
        guard let proxy = uniqueStatusBarScrollView else { return }
        Self.disableCompetingScrollsToTop(in: self, keeping: proxy)
        if !proxy.scrollsToTop {
            proxy.scrollsToTop = true
        }
    }

    private static func disableCompetingScrollsToTop(in view: UIView, keeping proxy: UIScrollView) {
        for subview in view.subviews {
            if let sv = subview as? UIScrollView {
                if sv === proxy {
                    continue
                }
                if sv.scrollsToTop {
                    sv.scrollsToTop = false
                }
            }
            disableCompetingScrollsToTop(in: subview, keeping: proxy)
        }
    }
}

/// Weak wrapper preventing the `WKUserContentController -> WKScriptMessageHandler` retain cycle.
/// Annotated `@MainActor` for Swift 6.0 `complete` strict-concurrency conformance to `WKScriptMessageHandler`.
@MainActor
private final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    weak var delegate: (any WKScriptMessageHandler)?

    init(delegate: any WKScriptMessageHandler) {
        self.delegate = delegate
        super.init()
    }

    func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage
    ) {
        delegate?.userContentController(userContentController, didReceive: message)
    }
}

/// Full-screen `WKWebView` container hosting the bundled MindWeave web experience
/// with native iOS speech recognition (`mwSpeech`), Face ID lock (`mwBiometrics`),
/// unified native UIKit/Apple SDK components (`mwNativeUI`), Sign in with Apple (`mwAuth`),
/// CoreHaptics, audio session, binary Share Sheet + `LPLinkMetadata`, clipboard,
/// 1pt status-bar tap-to-top proxy, frame-locked keyboard spring curve sync,
/// live `UIAccessibility` trait sync, public-API zoom lock, `NWPathMonitor` wake hooks,
/// and same-origin proxying.
@MainActor
struct WebContainerView: UIViewRepresentable {
    @ObservedObject var config: ServerConfigStore
    @ObservedObject var biometricLock: BiometricLockManager
    @ObservedObject var appearance: AppAppearanceStore

    /// Warm Gleb sunrise ivory backdrop (`#FAF6F0`) eliminating transparent compositing & FOUC.
    private static let porcelainUIColor = UIColor(
        red: 0.980,
        green: 0.965,
        blue: 0.941,
        alpha: 1.0
    )

    /// Dark obsidian backdrop (`#0F1114`) matching Auth Gate, Evening Mode, and Darkroom Lightbox.
    private static let obsidianUIColor = UIColor(
        red: 0.059,
        green: 0.067,
        blue: 0.078,
        alpha: 1.0
    )

    /// Encodes an arbitrary Swift string as a safe RFC 8259 JSON string literal for JS injection.
    static func jsonStringLiteral(_ value: String) -> String {
        guard let data = try? JSONSerialization.data(withJSONObject: [value], options: []),
              let encodedArray = String(data: data, encoding: .utf8),
              encodedArray.count >= 2 else {
            return "\"\""
        }
        return String(encodedArray.dropFirst().dropLast())
    }

    /// Document-start bootstrap script keeping all API requests same-origin on `mindweave://app/v1/*`,
    /// declaring native speech, Sign in with Apple & native UI readiness, injecting the per-launch native audio token,
    /// and gating debug surfaces strictly via `#if DEBUG`.
    static func bootstrapScriptSource(serverURL: String) -> String {
        let escapedAudioToken = jsonStringLiteral(NativeAudioStore.shared.sessionToken)
        #if DEBUG
        let escapedServerURL = jsonStringLiteral(serverURL)
        return """
        try { window.localStorage.removeItem('mw.apiBase'); } catch (e) {}
        window.__MW_NATIVE_IOS__ = true;
        window.__MW_IOS_NATIVE__ = true;
        window.__MW_SPEECH_NATIVE__ = true;
        window.__MW_NATIVE_UI__ = true;
        window.__MW_APPLE_AUTH_NATIVE__ = true;
        window.__MW_EDGE_PREARCHIVE_NATIVE__ = true;
        window.__MW_NATIVE_AUDIO_TOKEN = \(escapedAudioToken);
        window.__MW_DEBUG_BUILD__ = true;
        window.__MW_API_BASE__ = "";
        window.__MW_SERVER_URL__ = \(escapedServerURL);
        """
        #else
        _ = serverURL
        return """
        try { window.localStorage.removeItem('mw.apiBase'); } catch (e) {}
        window.__MW_NATIVE_IOS__ = true;
        window.__MW_IOS_NATIVE__ = true;
        window.__MW_SPEECH_NATIVE__ = true;
        window.__MW_NATIVE_UI__ = true;
        window.__MW_APPLE_AUTH_NATIVE__ = true;
        window.__MW_EDGE_PREARCHIVE_NATIVE__ = true;
        window.__MW_NATIVE_AUDIO_TOKEN = \(escapedAudioToken);
        window.__MW_DEBUG_BUILD__ = false;
        window.__MW_API_BASE__ = "";
        """
        #endif
    }

    private static func makeBootstrapUserScript(serverURL: String) -> WKUserScript {
        WKUserScript(
            source: bootstrapScriptSource(serverURL: serverURL),
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
    }

    func makeCoordinator() -> Coordinator {
        Coordinator(config: config, biometricLock: biometricLock, appearance: appearance)
    }

    func makeUIView(context: Context) -> WKWebView {
        let coordinator = context.coordinator
        let userContentController = WKUserContentController()
        userContentController.addUserScript(
            Self.makeBootstrapUserScript(serverURL: config.apiBaseURLString)
        )

        let weakBridge = WeakScriptMessageHandler(delegate: coordinator)
        for channel in BridgeChannel.allCases {
            userContentController.add(weakBridge, name: channel.rawValue)
        }

        let configuration = WKWebViewConfiguration()
        configuration.userContentController = userContentController
        configuration.websiteDataStore = .default()
        configuration.allowsInlineMediaPlayback = true
        configuration.mediaTypesRequiringUserActionForPlayback = []
        configuration.ignoresViewportScaleLimits = false
        configuration.defaultWebpagePreferences.allowsContentJavaScript = true
        configuration.setURLSchemeHandler(
            coordinator.schemeHandler,
            forURLScheme: MindWeaveSchemeHandler.scheme
        )

        let webView = MindWeaveWKWebView(frame: .zero, configuration: configuration)
        webView.uiDelegate = coordinator
        webView.navigationDelegate = coordinator
        webView.isOpaque = true
        let initialBg = appearance.isDarkBackdrop ? Self.obsidianUIColor : Self.porcelainUIColor
        webView.backgroundColor = initialBg
        webView.scrollView.backgroundColor = initialBg
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        webView.scrollView.isScrollEnabled = false
        webView.scrollView.bounces = false
        webView.scrollView.alwaysBounceVertical = false
        webView.scrollView.alwaysBounceHorizontal = false
        webView.scrollView.showsVerticalScrollIndicator = false
        webView.scrollView.showsHorizontalScrollIndicator = false
        // Status-bar tap is intercepted by our 1x1pt parked `statusBarTapProxy` (`01m`/`02g`).
        webView.scrollView.scrollsToTop = false
        webView.scrollView.keyboardDismissMode = .interactive
        // Public-API zoom lock (preserves native <textarea> double-tap text selection!)
        webView.scrollView.delegate = coordinator
        webView.scrollView.minimumZoomScale = 1.0
        webView.scrollView.maximumZoomScale = 1.0
        webView.scrollView.pinchGestureRecognizer?.isEnabled = false
        webView.allowsBackForwardNavigationGestures = false
        webView.isFindInteractionEnabled = true

        #if DEBUG
        if #available(iOS 16.4, *) {
            webView.isInspectable = true
        }
        // Unobtrusive 3-finger double-tap shortcut (Debug builds ONLY).
        let serverConfigTap = UITapGestureRecognizer(
            target: coordinator,
            action: #selector(Coordinator.handleServerConfigGesture)
        )
        serverConfigTap.numberOfTouchesRequired = 3
        serverConfigTap.numberOfTapsRequired = 2
        serverConfigTap.cancelsTouchesInView = false
        serverConfigTap.delegate = coordinator
        webView.addGestureRecognizer(serverConfigTap)
        #endif

        coordinator.attach(webView: webView)
        webView.load(URLRequest(url: MindWeaveSchemeHandler.entryURL))
        return webView
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {
        let coordinator = context.coordinator
        let targetBg = appearance.isDarkBackdrop ? Self.obsidianUIColor : Self.porcelainUIColor
        if uiView.backgroundColor != targetBg {
            uiView.backgroundColor = targetBg
            uiView.scrollView.backgroundColor = targetBg
        }

        #if DEBUG
        if coordinator.lastServerURL != config.apiBaseURLString {
            coordinator.lastServerURL = config.apiBaseURLString
            let controller = uiView.configuration.userContentController
            controller.removeAllUserScripts()
            controller.addUserScript(
                Self.makeBootstrapUserScript(serverURL: config.apiBaseURLString)
            )
            coordinator.syncRuntimeGlobals(in: uiView)
        }
        #endif

        if coordinator.lastReloadToken != config.reloadToken {
            coordinator.lastReloadToken = config.reloadToken
            coordinator.markWebAppNotReadyForReload()
            coordinator.schemeHandler.cancelAllTasks()
            uiView.load(URLRequest(url: MindWeaveSchemeHandler.entryURL))
        }
    }

    static func dismantleUIView(_ uiView: WKWebView, coordinator: Coordinator) {
        coordinator.teardown(webView: uiView)
    }

    // MARK: - Coordinator

    @MainActor
    final class Coordinator: NSObject,
        WKScriptMessageHandler,
        WKUIDelegate,
        WKNavigationDelegate,
        UIScrollViewDelegate,
        UIGestureRecognizerDelegate {
        private nonisolated static let logger = Logger(subsystem: "app.mindweave.ios", category: "WebBridge")

        let config: ServerConfigStore
        let biometricLock: BiometricLockManager
        let appearance: AppAppearanceStore
        let schemeHandler: MindWeaveSchemeHandler
        private var speechEngine: NativeSpeechEngine?
        private var nativeUI: NativeUICoordinator?
        private var nativeAuth: NativeAuthCoordinator?
        private var edgePrearchive: EdgePrearchiveCoordinator?
        private var statusBarTapProxy: UIScrollView?
        private let pathMonitor = NWPathMonitor()
        private let pathMonitorQueue = DispatchQueue(label: "app.mindweave.netpath", qos: .utility)
        private var lastPathSatisfied: Bool = false
        private var notificationObservers: [NSObjectProtocol] = []
        private var recentTerminateUptimes: [TimeInterval] = []
        private var isWebAppReady: Bool = false
        private var pendingShortcutQueue: [String] = []
        private var pendingPasscodeFallbackLift: (@MainActor () -> Void)?
        var lastReloadToken: UUID
        var lastServerURL: String
        weak var webView: WKWebView?

        init(
            config: ServerConfigStore,
            biometricLock: BiometricLockManager,
            appearance: AppAppearanceStore
        ) {
            self.config = config
            self.biometricLock = biometricLock
            self.appearance = appearance
            self.schemeHandler = MindWeaveSchemeHandler(config: config)
            self.lastReloadToken = config.reloadToken
            self.lastServerURL = config.apiBaseURLString
            super.init()

            let engine = NativeSpeechEngine { [weak self] json in
                self?.emitNativeEventJSON(json)
            }
            self.speechEngine = engine
            self.biometricLock.isVoiceRecordingActive = { [weak engine] in
                engine?.isActivelyRecording ?? false
            }
            self.biometricLock.onPasscodeDisabledFallback = { [weak self] notice, liftCurtain in
                guard let self else { return }
                self.handlePasscodeDisabledFallback(notice: notice, liftCurtain: liftCurtain)
            }

            self.nativeUI = NativeUICoordinator(
                config: config,
                biometricLock: biometricLock,
                appearance: appearance,
                onWebAppReady: { [weak self] in
                    self?.handleWebAppReady()
                }
            ) { [weak self] dict in
                self?.emitNativeEventDict(dict)
            }

            self.nativeAuth = NativeAuthCoordinator(biometricLock: biometricLock) { [weak self] dict in
                self?.emitNativeEventDict(dict)
            }

            self.edgePrearchive = EdgePrearchiveCoordinator { [weak self] dict in
                self?.emitNativeEventDict(dict)
            }
        }

        func attach(webView: WKWebView) {
            self.webView = webView
            installStatusBarTapProxy(on: webView)
            startSystemObservers()
            startNetworkPathMonitor()
        }

        func teardown(webView: WKWebView) {
            isWebAppReady = false
            pendingShortcutQueue.removeAll()
            pendingPasscodeFallbackLift = nil
            for observer in notificationObservers {
                NotificationCenter.default.removeObserver(observer)
            }
            notificationObservers.removeAll()
            pathMonitor.cancel()

            if let mwWebView = webView as? MindWeaveWKWebView {
                mwWebView.uniqueStatusBarScrollView = nil
            }
            statusBarTapProxy?.delegate = nil
            statusBarTapProxy?.removeFromSuperview()
            statusBarTapProxy = nil

            nativeUI?.teardown()
            nativeUI = nil

            nativeAuth?.teardown()
            nativeAuth = nil

            edgePrearchive?.teardown()
            edgePrearchive = nil

            speechEngine?.shutdown()
            speechEngine = nil
            UIApplication.shared.isIdleTimerDisabled = false

            let controller = webView.configuration.userContentController
            for channel in BridgeChannel.allCases {
                controller.removeScriptMessageHandler(forName: channel.rawValue)
            }
            controller.removeAllUserScripts()
            schemeHandler.cancelAllTasks()
            webView.scrollView.delegate = nil
            webView.uiDelegate = nil
            webView.navigationDelegate = nil
        }

        func markWebAppNotReadyForReload() {
            isWebAppReady = false
        }

        private func handleWebAppReady() {
            isWebAppReady = true
            flushPendingShortcutIfNeeded()
        }

        /// Fail-closed passcode-off fallback (`P0-12`): purges native audio/temp caches, proxy tasks,
        /// cookies, WebKit disk/memory caches, and `localStorage` session tokens BEFORE dispatching
        /// `biometrics.passcodeFallback` to JS, and lifts the privacy curtain ONLY after verifying
        /// `#authGateOverlay` is open (or reloading cleanly onto the Auth Gate if JS wasn't mounted).
        private func handlePasscodeDisabledFallback(
            notice: String,
            liftCurtain: @escaping @MainActor () -> Void
        ) {
            speechEngine?.cancel(sessionId: nil)
            _ = NativeAudioStore.shared.purgeAllLocalAudio()
            nativeUI?.purgeTransientCaches()
            schemeHandler.cancelAllTasks()
            schemeHandler.clearSessionCookies()

            let eventDict: [String: Any] = [
                "type": "biometrics.passcodeFallback",
                "reason": "passcode_not_set",
                "requireReauth": true,
                "enabled": false,
                "notice": notice,
            ]
            let eventJSON: String
            if let data = try? JSONSerialization.data(withJSONObject: eventDict, options: []),
               let encoded = String(data: data, encoding: .utf8) {
                eventJSON = encoded
            } else {
                eventJSON = #"{"type":"biometrics.passcodeFallback","reason":"passcode_not_set","requireReauth":true,"enabled":false}"#
            }

            let dataTypes: Set<String> = [
                WKWebsiteDataTypeCookies,
                WKWebsiteDataTypeDiskCache,
                WKWebsiteDataTypeMemoryCache,
            ]
            WKWebsiteDataStore.default().removeData(ofTypes: dataTypes, modifiedSince: .distantPast) { [weak self] in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    guard let activeWebView = self.webView else {
                        liftCurtain()
                        return
                    }
                    let reauthJS = """
                    (function(){
                      try {
                        window.localStorage.removeItem('mw_v16_session');
                        window.localStorage.removeItem('mw.session');
                        window.localStorage.removeItem('mw_v17_silver_pin');
                      } catch (e) {}
                      if (window.__mwNativeEvent) {
                        window.__mwNativeEvent(\(eventJSON));
                      }
                      var gate = document.getElementById('authGateOverlay');
                      return Boolean(gate && gate.classList.contains('is-open'));
                    })();
                    """
                    activeWebView.evaluateJavaScript(reauthJS) { [weak self] result, error in
                        if let error {
                            let nsErr = error as NSError
                            Self.logger.error(
                                "evaluateJavaScript(passcodeFallback) failed: domain=\(nsErr.domain, privacy: .public) code=\(nsErr.code, privacy: .public) desc=\(nsErr.localizedDescription, privacy: .public)"
                            )
                        }
                        let authGateOpen = (result as? Bool) == true
                        Task { @MainActor [weak self] in
                            guard let self else { return }
                            if authGateOpen {
                                liftCurtain()
                            } else {
                                // Fail-closed: reload cleanly onto Auth Gate (localStorage already wiped) before lifting curtain!
                                self.pendingPasscodeFallbackLift = liftCurtain
                                self.isWebAppReady = false
                                activeWebView.load(URLRequest(url: MindWeaveSchemeHandler.entryURL))
                            }
                        }
                    }
                }
            }
        }

        private func enqueueOrEmitShortcut(_ shortcutType: String) {
            guard !shortcutType.isEmpty else { return }
            // Drain any matching cold-start box entry once Coordinator owns delivery.
            _ = MindWeaveAppDelegate.consumePendingShortcut()
            if isWebAppReady {
                emitShortcutAction(shortcutType)
            } else if !pendingShortcutQueue.contains(shortcutType) {
                pendingShortcutQueue.append(shortcutType)
            }
        }

        private func flushPendingShortcutIfNeeded() {
            if let pendingShortcut = MindWeaveAppDelegate.consumePendingShortcut(),
               !pendingShortcut.isEmpty,
               !pendingShortcutQueue.contains(pendingShortcut) {
                pendingShortcutQueue.append(pendingShortcut)
            }
            guard isWebAppReady, !pendingShortcutQueue.isEmpty else { return }
            let queued = pendingShortcutQueue
            pendingShortcutQueue.removeAll()
            for shortcutType in queued {
                emitShortcutAction(shortcutType)
            }
        }

        /// Evaluates JavaScript on `WKWebView` and logs any failure with a non-PII diagnostic
        /// (`context`, `domain`, `code`, `localizedDescription`) instead of swallowing errors (`MW-095`).
        private func evaluateJS(_ script: String, context: String, in targetWebView: WKWebView? = nil) {
            guard let activeWebView = targetWebView ?? webView else { return }
            activeWebView.evaluateJavaScript(script) { _, error in
                if let error {
                    let nsErr = error as NSError
                    Self.logger.error(
                        "evaluateJavaScript(\(context, privacy: .public)) failed: domain=\(nsErr.domain, privacy: .public) code=\(nsErr.code, privacy: .public) desc=\(nsErr.localizedDescription, privacy: .public)"
                    )
                }
            }
        }

        /// Transparent `1x1pt` parked scroll view (`contentSize = (1, 2)`, `contentOffset.y = 1`,
        /// `scrollsToTop = true`) designated as the SOLE `scrollsToTop` scroll view inside `WKWebView`
        /// so tapping the iOS status bar reliably emits `statusbar.tap` (`MW-045`).
        private func installStatusBarTapProxy(on webView: WKWebView) {
            statusBarTapProxy?.removeFromSuperview()
            let proxy = UIScrollView(frame: CGRect(x: 0, y: 0, width: 1, height: 1))
            proxy.backgroundColor = .clear
            proxy.isUserInteractionEnabled = false
            proxy.isAccessibilityElement = false
            proxy.showsVerticalScrollIndicator = false
            proxy.showsHorizontalScrollIndicator = false
            proxy.contentInsetAdjustmentBehavior = .never
            proxy.contentSize = CGSize(width: 1, height: 2)
            proxy.contentOffset = CGPoint(x: 0, y: 1)
            proxy.scrollsToTop = true
            proxy.delegate = self
            webView.addSubview(proxy)
            statusBarTapProxy = proxy
            if let mwWebView = webView as? MindWeaveWKWebView {
                mwWebView.uniqueStatusBarScrollView = proxy
                mwWebView.enforceUniqueStatusBarScrollProxy()
            }
        }

        /// Single unified Swift→JS push channel (`window.__mwNativeEvent?.(<json>)`).
        func emitNativeEventJSON(_ json: String) {
            let js = "window.__mwNativeEvent && window.__mwNativeEvent(\(json));"
            evaluateJS(js, context: "nativeEvent")
        }

        private func emitNativeEventDict(_ dict: [String: Any]) {
            guard let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
                  let json = String(data: data, encoding: .utf8) else {
                return
            }
            emitNativeEventJSON(json)
        }

        func syncRuntimeGlobals(in webView: WKWebView) {
            let escapedAudioToken = WebContainerView.jsonStringLiteral(NativeAudioStore.shared.sessionToken)
            #if DEBUG
            let escaped = WebContainerView.jsonStringLiteral(config.apiBaseURLString)
            let js = """
            try { window.localStorage.removeItem('mw.apiBase'); } catch (e) {}
            window.__MW_NATIVE_IOS__ = true;
            window.__MW_IOS_NATIVE__ = true;
            window.__MW_SPEECH_NATIVE__ = true;
            window.__MW_NATIVE_UI__ = true;
            window.__MW_APPLE_AUTH_NATIVE__ = true;
            window.__MW_EDGE_PREARCHIVE_NATIVE__ = true;
            window.__MW_NATIVE_AUDIO_TOKEN = \(escapedAudioToken);
            window.__MW_DEBUG_BUILD__ = true;
            window.__MW_API_BASE__ = "";
            window.__MW_SERVER_URL__ = \(escaped);
            """
            #else
            let js = """
            try { window.localStorage.removeItem('mw.apiBase'); } catch (e) {}
            window.__MW_NATIVE_IOS__ = true;
            window.__MW_IOS_NATIVE__ = true;
            window.__MW_SPEECH_NATIVE__ = true;
            window.__MW_NATIVE_UI__ = true;
            window.__MW_APPLE_AUTH_NATIVE__ = true;
            window.__MW_EDGE_PREARCHIVE_NATIVE__ = true;
            window.__MW_NATIVE_AUDIO_TOKEN = \(escapedAudioToken);
            window.__MW_DEBUG_BUILD__ = false;
            window.__MW_API_BASE__ = "";
            """
            #endif
            evaluateJS(js, context: "syncRuntimeGlobals", in: webView)
        }

        #if DEBUG
        @objc func handleServerConfigGesture() {
            NativeHaptics.shared.trigger("selection")
            config.showConfigSheet = true
        }
        #endif

        // MARK: - Keyboard Spring Sync, Accessibility Trait Sync & Quick Actions Observers

        private func startSystemObservers() {
            for observer in notificationObservers {
                NotificationCenter.default.removeObserver(observer)
            }
            notificationObservers.removeAll()

            // Pre-capture `@MainActor` UIResponder notification keys as Sendable `String`s so
            // non-`Sendable` `Notification` NEVER crosses into `MainActor.assumeIsolated`!
            let frameEndKey = UIResponder.keyboardFrameEndUserInfoKey
            let durationKey = UIResponder.keyboardAnimationDurationUserInfoKey
            let curveKey = UIResponder.keyboardAnimationCurveUserInfoKey

            let kbChangeObserver = NotificationCenter.default.addObserver(
                forName: UIResponder.keyboardWillChangeFrameNotification,
                object: nil,
                queue: .main
            ) { [weak self] note in
                let endFrame = (note.userInfo?[frameEndKey] as? NSValue)?.cgRectValue
                let durationSec = (note.userInfo?[durationKey] as? NSNumber)?.doubleValue ?? 0.25
                let curveRaw = (note.userInfo?[curveKey] as? NSNumber)?.intValue ?? 7
                MainActor.assumeIsolated {
                    self?.handleKeyboardFrame(
                        endFrame: endFrame,
                        durationSec: durationSec,
                        curveRaw: curveRaw,
                        isHide: false
                    )
                }
            }

            let kbHideObserver = NotificationCenter.default.addObserver(
                forName: UIResponder.keyboardWillHideNotification,
                object: nil,
                queue: .main
            ) { [weak self] note in
                let durationSec = (note.userInfo?[durationKey] as? NSNumber)?.doubleValue ?? 0.25
                let curveRaw = (note.userInfo?[curveKey] as? NSNumber)?.intValue ?? 7
                MainActor.assumeIsolated {
                    self?.handleKeyboardFrame(
                        endFrame: nil,
                        durationSec: durationSec,
                        curveRaw: curveRaw,
                        isHide: true
                    )
                }
            }

            let a11yNames: [Notification.Name] = [
                UIContentSizeCategory.didChangeNotification,
                UIAccessibility.reduceMotionStatusDidChangeNotification,
                UIAccessibility.voiceOverStatusDidChangeNotification,
                UIAccessibility.boldTextStatusDidChangeNotification,
            ]
            var observers: [NSObjectProtocol] = [kbChangeObserver, kbHideObserver]
            for name in a11yNames {
                let obs = NotificationCenter.default.addObserver(
                    forName: name,
                    object: nil,
                    queue: .main
                ) { [weak self] _ in
                    MainActor.assumeIsolated {
                        self?.syncAccessibilityTraits()
                    }
                }
                observers.append(obs)
            }

            let shortcutObs = NotificationCenter.default.addObserver(
                forName: .mindWeaveShortcutAction,
                object: nil,
                queue: .main
            ) { [weak self] note in
                let shortcutType = (note.userInfo?["shortcutType"] as? String) ?? ""
                MainActor.assumeIsolated {
                    guard !shortcutType.isEmpty else { return }
                    self?.enqueueOrEmitShortcut(shortcutType)
                }
            }
            observers.append(shortcutObs)

            notificationObservers = observers
        }

        private static func cssCurve(for curveRaw: Int) -> String {
            switch curveRaw {
            case 0: return "ease-in-out"
            case 1: return "ease-in"
            case 2: return "ease-out"
            case 3: return "linear"
            default:
                // Apple's standard iOS 7-26 keyboard spring curve (`rawValue == 7`)
                return "cubic-bezier(0.38, 0.7, 0.125, 1)"
            }
        }

        private func handleKeyboardFrame(
            endFrame: CGRect?,
            durationSec: Double,
            curveRaw: Int,
            isHide: Bool
        ) {
            guard let webView else { return }
            let insetPx: Int
            if isHide {
                insetPx = 0
            } else if let endFrame {
                let webFrameInWindow = webView.convert(webView.bounds, to: nil)
                let screenBounds = webView.window?.windowScene?.screen.bounds
                    ?? webView.window?.bounds
                    ?? webFrameInWindow
                let endFrameInWindow = webView.window?.convert(endFrame, from: nil) ?? endFrame
                let intersection = webFrameInWindow.intersection(endFrameInWindow)
                // iPad floating / undocked / split-width keyboard: `endFrame.maxY < screen.bounds.height`
                // or narrower than full screen -> force `--mw-kb-inset: 0px` so sheets never fly off-screen (`MW-045`).
                let isUndockedFromScreenBottom = endFrame.maxY < (screenBounds.height - 24.0)
                let isFloatingWidth = endFrame.width < (screenBounds.width - 20.0)
                let isDockedAtWebBottom = abs(endFrameInWindow.maxY - webFrameInWindow.maxY) < 24.0
                if intersection.isNull || intersection.isEmpty
                    || isUndockedFromScreenBottom
                    || isFloatingWidth
                    || !isDockedAtWebBottom {
                    insetPx = 0
                } else {
                    insetPx = Int(max(0.0, intersection.height).rounded())
                }
            } else {
                return
            }
            let durationMs = max(0, Int((durationSec * 1000.0).rounded()))
            let curveCss = Self.cssCurve(for: curveRaw)

            // Guarded async offset clamp avoids synchronous WebKit cursor-scroll fighting (`MW-045`).
            if abs(webView.scrollView.contentOffset.x) > 0.5 || abs(webView.scrollView.contentOffset.y) > 0.5 {
                DispatchQueue.main.async { [weak webView] in
                    MainActor.assumeIsolated {
                        guard let sv = webView?.scrollView else { return }
                        if abs(sv.contentOffset.x) > 0.5 || abs(sv.contentOffset.y) > 0.5 {
                            sv.setContentOffset(.zero, animated: false)
                        }
                    }
                }
            }

            let kbOpenJS = insetPx > 0 ? "true" : "false"
            let escapedCurve = WebContainerView.jsonStringLiteral(curveCss)
            let cssJS = """
            (function(){
              var r = document.documentElement.style;
              r.setProperty('--mw-kb-inset', '\(insetPx)px');
              r.setProperty('--kb-inset', '\(insetPx)px');
              r.setProperty('--mw-kb-dur', '\(durationMs)ms');
              r.setProperty('--mw-kb-curve', \(escapedCurve));
              document.documentElement.classList.toggle('is-kb-open', \(kbOpenJS));
            })();
            """
            evaluateJS(cssJS, context: "keyboardFrame", in: webView)
            emitNativeEventDict([
                "type": "keyboard.change",
                "height": insetPx,
                "durationMs": durationMs,
                "curve": curveRaw,
                "curveCss": curveCss,
            ])
        }

        private static func dynamicTypeScale(for category: UIContentSizeCategory) -> Double {
            switch category {
            case .extraSmall: return 0.85
            case .small: return 0.90
            case .medium: return 0.95
            case .large: return 1.00
            case .extraLarge: return 1.12
            case .extraExtraLarge: return 1.24
            case .extraExtraExtraLarge: return 1.35
            case .accessibilityMedium: return 1.48
            case .accessibilityLarge: return 1.60
            case .accessibilityExtraLarge: return 1.72
            case .accessibilityExtraExtraLarge: return 1.80
            case .accessibilityExtraExtraExtraLarge: return 1.85
            default: return 1.00
            }
        }

        private func syncAccessibilityTraits() {
            guard let webView else { return }
            let category = UIApplication.shared.preferredContentSizeCategory
            let scale = Self.dynamicTypeScale(for: category)
            let reduceMotion = UIAccessibility.isReduceMotionEnabled
            let voiceOver = UIAccessibility.isVoiceOverRunning
            let boldText = UIAccessibility.isBoldTextEnabled

            let scaleStr = String(format: "%.2f", scale)
            let reduceMotionJS = reduceMotion ? "true" : "false"
            let cssJS = """
            (function(){
              document.documentElement.style.setProperty('--mw-dynamic-type-scale', '\(scaleStr)');
              document.documentElement.classList.toggle('mw-reduce-motion', \(reduceMotionJS));
            })();
            """
            evaluateJS(cssJS, context: "accessibilityTraits", in: webView)
            emitNativeEventDict([
                "type": "a11y.change",
                "preferredContentSize": category.rawValue,
                "dynamicTypeScale": scale,
                "fontScale": scale,
                "reduceMotion": reduceMotion,
                "voiceOver": voiceOver,
                "boldText": boldText,
            ])
        }

        private func emitShortcutAction(_ shortcutType: String) {
            let shortAction: String
            switch shortcutType {
            case "app.mindweave.shortcut.capture":
                shortAction = "capture"
            case "app.mindweave.shortcut.chat":
                shortAction = "chat"
            case "app.mindweave.shortcut.archives":
                shortAction = "archives"
            default:
                shortAction = shortcutType
            }
            emitNativeEventDict([
                "type": "shortcut.action",
                "shortcutType": shortcutType,
                "action": shortAction,
            ])
        }

        // MARK: - NWPathMonitor Subway/Elevator Recovery Wake Hook (BUG-SQ-5)

        private func startNetworkPathMonitor() {
            pathMonitor.pathUpdateHandler = { [weak self] path in
                let satisfied = (path.status == .satisfied)
                let iface: String
                if path.usesInterfaceType(.wifi) {
                    iface = "wifi"
                } else if path.usesInterfaceType(.cellular) {
                    iface = "cellular"
                } else {
                    iface = "other"
                }
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let wasSatisfied = self.lastPathSatisfied
                    self.lastPathSatisfied = satisfied
                    if satisfied && !wasSatisfied {
                        self.emitNativeEventDict([
                            "type": "network.ready",
                            "interface": iface,
                        ])
                    }
                }
            }
            pathMonitor.start(queue: pathMonitorQueue)
        }

        // MARK: - UIScrollViewDelegate (Status-Bar Tap-to-Top Proxy + Public-API Zoom Lock)

        func scrollViewShouldScrollToTop(_ scrollView: UIScrollView) -> Bool {
            if scrollView === statusBarTapProxy {
                NativeHaptics.shared.trigger("porcelainTick")
                emitNativeEventDict(["type": "statusbar.tap"])
                // Keep proxy parked at y=1 so every subsequent status-bar tap fires reliably!
                scrollView.setContentOffset(CGPoint(x: 0, y: 1), animated: false)
                return false
            }
            return false
        }

        func scrollViewDidScroll(_ scrollView: UIScrollView) {
            guard scrollView === webView?.scrollView else { return }
            if abs(scrollView.contentOffset.x) > 0.5 || abs(scrollView.contentOffset.y) > 0.5 {
                // Async clamp prevents synchronous cursor-scroll fighting during multiline text editing (`MW-045`).
                DispatchQueue.main.async { [weak scrollView] in
                    MainActor.assumeIsolated {
                        guard let sv = scrollView else { return }
                        if abs(sv.contentOffset.x) > 0.5 || abs(sv.contentOffset.y) > 0.5 {
                            sv.setContentOffset(.zero, animated: false)
                        }
                    }
                }
            }
        }

        func viewForZooming(in scrollView: UIScrollView) -> UIView? {
            nil
        }

        func scrollViewWillBeginZooming(_ scrollView: UIScrollView, with view: UIView?) {
            scrollView.pinchGestureRecognizer?.isEnabled = false
        }

        // MARK: - UIGestureRecognizerDelegate

        func gestureRecognizer(
            _ gestureRecognizer: UIGestureRecognizer,
            shouldRecognizeSimultaneouslyWith otherGestureRecognizer: UIGestureRecognizer
        ) -> Bool {
            true
        }

        // MARK: - WKScriptMessageHandler (Strict Main-Frame + mindweave://app Origin Enforcement — MW-011)

        private static func isTrustedBridgeMessage(_ message: WKScriptMessage) -> Bool {
            let frame = message.frameInfo
            guard frame.isMainFrame else {
                return false
            }
            let originProto = frame.securityOrigin.`protocol`.lowercased()
            let originHost = frame.securityOrigin.host.lowercased()
            guard originProto == MindWeaveSchemeHandler.scheme,
                  originHost == MindWeaveSchemeHandler.appHost else {
                return false
            }
            guard let requestURL = frame.request.url,
                  requestURL.scheme?.lowercased() == MindWeaveSchemeHandler.scheme,
                  requestURL.host?.lowercased() == MindWeaveSchemeHandler.appHost else {
                return false
            }
            return true
        }

        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            guard Self.isTrustedBridgeMessage(message) else {
                Self.logger.warning(
                    "Rejected untrusted bridge message on channel=\(message.name, privacy: .public) isMainFrame=\(message.frameInfo.isMainFrame)"
                )
                return
            }

            guard let channel = BridgeChannel(rawValue: message.name) else {
                return
            }

            switch channel {
            case .haptic:
                handleHapticMessage(message.body)
            case .share:
                handleShareMessage(message.body)
            case .clipboard:
                handleClipboardMessage(message.body)
            case .audio:
                handleAudioMessage(message.body)
            case .speech:
                speechEngine?.handleBridgeMessage(message.body)
            case .biometrics:
                handleBiometricsMessage(message.body)
            case .nativeUI:
                nativeUI?.handleBridgeMessage(message.body, webView: webView)
            case .auth:
                nativeAuth?.handleBridgeMessage(message.body)
            case .edgePrearchive:
                edgePrearchive?.handleBridgeMessage(message.body)
            #if DEBUG
            case .config:
                handleConfigMessage(message.body)
            #endif
            }
        }

        private func makeBiometricsResultPayload(
            reqId: String,
            ok: Bool,
            caps: BiometricCapabilities,
            enabledOverride: Bool? = nil,
            graceOverride: Int? = nil,
            error: String? = nil
        ) -> [String: Any] {
            let resolvedEnabled = enabledOverride ?? caps.enabled
            let resolvedGrace = graceOverride ?? caps.graceSeconds
            var payload: [String: Any] = [
                "type": "biometrics.result",
                "reqId": reqId,
                "ok": ok,
                "available": caps.available,
                "enabled": resolvedEnabled,
                "isEnabled": resolvedEnabled,
                "locked": caps.locked,
                "biometryKind": caps.biometryKind,
                "biometryType": caps.biometryKind,
                "labelCn": caps.labelCn,
                "graceSeconds": resolvedGrace,
            ]
            if let error, !error.isEmpty {
                payload["error"] = error
            }
            return payload
        }

        private func handleBiometricsMessage(_ body: Any) {
            guard let dict = body as? [String: Any] else { return }
            let reqId = (dict["reqId"] as? String) ?? ""
            let action = ((dict["action"] as? String) ?? "getState")
                .trimmingCharacters(in: .whitespacesAndNewlines)
                .lowercased()

            switch action {
            case "status", "getstatus", "getstate", "state":
                let caps = biometricLock.capabilities()
                emitNativeEventDict(makeBiometricsResultPayload(reqId: reqId, ok: true, caps: caps))
            case "setgrace":
                let secs = (dict["graceSeconds"] as? NSNumber)?.intValue ?? 0
                let applied = biometricLock.setGraceSeconds(secs)
                let caps = biometricLock.capabilities()
                emitNativeEventDict(
                    makeBiometricsResultPayload(reqId: reqId, ok: true, caps: caps, graceOverride: applied)
                )
            case "setenabled":
                let targetEnabled = (dict["enabled"] as? Bool) ?? false
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let outcome = await self.biometricLock.setLockEnabled(targetEnabled)
                    let caps = self.biometricLock.capabilities()
                    self.emitNativeEventDict(
                        self.makeBiometricsResultPayload(
                            reqId: reqId,
                            ok: outcome.ok,
                            caps: caps,
                            enabledOverride: outcome.enabled,
                            error: outcome.error
                        )
                    )
                }
            case "unlock":
                biometricLock.triggerUnlock(userInitiated: true)
            default:
                if !reqId.isEmpty {
                    let caps = biometricLock.capabilities()
                    emitNativeEventDict(
                        makeBiometricsResultPayload(
                            reqId: reqId,
                            ok: false,
                            caps: caps,
                            error: "unsupported_action"
                        )
                    )
                }
            }
        }

        private func handleHapticMessage(_ body: Any) {
            if let style = body as? String {
                NativeHaptics.shared.trigger(style)
                return
            }
            guard let dict = body as? [String: Any] else {
                NativeHaptics.shared.trigger("light")
                return
            }
            let style = (dict["style"] as? String)
                ?? (dict["type"] as? String)
                ?? (dict["kind"] as? String)
                ?? "light"
            if (dict["prepare"] as? Bool) == true
                || ((dict["action"] as? String)?.lowercased() == "prepare") {
                NativeHaptics.shared.prepare(style)
                return
            }
            let tier = (dict["tier"] as? String)?.lowercased()
            let resolvedStyle = (tier == "silver" && style.lowercased() == "memoryseal")
                ? "memorySealSilver"
                : style
            let intensity = (dict["intensity"] as? NSNumber).map { CGFloat($0.doubleValue) }
            NativeHaptics.shared.trigger(resolvedStyle, intensity: intensity)
        }

        private func handleShareMessage(_ body: Any) {
            if let text = body as? String {
                presentNativeShare(
                    title: nil,
                    text: text,
                    filename: nil,
                    biometricLock: biometricLock
                )
                return
            }
            guard let dict = body as? [String: Any] else {
                return
            }
            let reqId = (dict["reqId"] as? String) ?? ""
            let title = dict["title"] as? String
            let text = (dict["text"] as? String) ?? (dict["content"] as? String)
            let filename = dict["filename"] as? String
            let urlString = dict["url"] as? String
            let base64Data = (dict["base64Data"] as? String)
                ?? (dict["base64"] as? String)
                ?? (dict["binaryBase64"] as? String)
            let mimeType = dict["mimeType"] as? String

            presentNativeShare(
                title: title,
                text: text,
                filename: filename,
                urlString: urlString,
                base64Data: base64Data,
                mimeType: mimeType,
                biometricLock: biometricLock
            ) { [weak self] completed, activityType, errorMessage in
                guard let self else { return }
                var payload: [String: Any] = [
                    "type": "share.result",
                    "reqId": reqId,
                    "ok": (errorMessage == nil),
                    "completed": completed,
                ]
                if let activityType, !activityType.isEmpty {
                    payload["activityType"] = activityType
                }
                if let errorMessage, !errorMessage.isEmpty {
                    payload["error"] = errorMessage
                }
                self.emitNativeEventDict(payload)
            }
        }

        private func handleClipboardMessage(_ body: Any) {
            if let text = body as? String {
                UIPasteboard.general.string = text
                return
            }
            if let dict = body as? [String: Any],
               let text = (dict["text"] as? String) ?? (dict["value"] as? String) {
                let reqId = (dict["reqId"] as? String) ?? ""
                if (dict["localOnly"] as? Bool) == true {
                    var forward: [String: Any] = [
                        "action": "copySensitive",
                        "text": text,
                        "reqId": reqId,
                    ]
                    if let ttl = dict["ttlSeconds"] {
                        forward["ttlSeconds"] = ttl
                    }
                    nativeUI?.handleBridgeMessage(forward, webView: webView)
                } else {
                    UIPasteboard.general.string = text
                    if !reqId.isEmpty {
                        emitNativeEventDict([
                            "type": "clipboard.result",
                            "reqId": reqId,
                            "ok": true,
                            "localOnly": false,
                        ])
                    }
                }
            }
        }

        private func handleAudioMessage(_ body: Any) {
            if let command = body as? String {
                let normalized = command.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if normalized == "purgeall" || normalized == "purge" || normalized == "wipe" {
                    performLocalAudioAndSessionPurge(reqId: "")
                    return
                }
                NativeAudioSession.handleCommand(normalized)
                return
            }
            if let dict = body as? [String: Any] {
                let reqId = (dict["reqId"] as? String) ?? ""
                let command = ((dict["action"] as? String)
                    ?? (dict["mode"] as? String)
                    ?? (dict["category"] as? String)
                    ?? "playAndRecord")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                    .lowercased()

                switch command {
                case "purgeall", "purge", "wipe", "clearall":
                    performLocalAudioAndSessionPurge(reqId: reqId)
                case "delete", "discard", "acknowledgeuploaded":
                    let sid = ((dict["sessionId"] as? String) ?? (dict["draftId"] as? String) ?? "")
                        .trimmingCharacters(in: .whitespacesAndNewlines)
                    if !sid.isEmpty {
                        NativeAudioStore.shared.discard(sessionId: sid)
                    }
                    if !reqId.isEmpty {
                        emitNativeEventDict([
                            "type": "audio.result",
                            "reqId": reqId,
                            "action": "delete",
                            "ok": !sid.isEmpty,
                            "sessionId": sid,
                        ])
                    }
                default:
                    NativeAudioSession.handleCommand(command)
                    if !reqId.isEmpty {
                        emitNativeEventDict([
                            "type": "audio.result",
                            "reqId": reqId,
                            "action": command,
                            "ok": true,
                        ])
                    }
                }
                return
            }
            NativeAudioSession.activateForVoiceAndPlayback()
        }

        /// Wipes all local `.m4a`/`.json` recordings, temp preview/share files, and HTTP/WebKit caches
        /// when the user logs out or deletes their account (`MW-010`).
        private func performLocalAudioAndSessionPurge(reqId: String) {
            speechEngine?.cancel(sessionId: nil)
            let deletedCount = NativeAudioStore.shared.purgeAllLocalAudio()
            schemeHandler.clearSessionCookies()

            let dataTypes: Set<String> = [
                WKWebsiteDataTypeCookies,
                WKWebsiteDataTypeDiskCache,
                WKWebsiteDataTypeMemoryCache,
            ]
            WKWebsiteDataStore.default().removeData(ofTypes: dataTypes, modifiedSince: .distantPast) { [weak self] in
                Task { @MainActor [weak self] in
                    self?.emitNativeEventDict([
                        "type": "audio.result",
                        "reqId": reqId,
                        "action": "purgeAll",
                        "ok": true,
                        "deletedCount": deletedCount,
                    ])
                }
            }
        }

        #if DEBUG
        private func handleConfigMessage(_ body: Any) {
            if let str = body as? String {
                let trimmed = str.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.lowercased() == "reload" {
                    config.triggerReload()
                } else if trimmed.lowercased().hasPrefix("http://") || trimmed.lowercased().hasPrefix("https://") {
                    _ = config.updateBaseURL(trimmed)
                } else {
                    config.showConfigSheet = true
                }
                return
            }

            if let dict = body as? [String: Any] {
                if let action = (dict["action"] as? String)?.lowercased() {
                    if action == "open" || action == "show" {
                        config.showConfigSheet = true
                        return
                    }
                    if action == "reload" {
                        config.triggerReload()
                        return
                    }
                }
                if dict.keys.contains("apiBase") {
                    let apiBase = (dict["apiBase"] as? String)?
                        .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                    if apiBase.isEmpty {
                        config.resetToDefault()
                    } else {
                        _ = config.updateBaseURL(apiBase)
                    }
                    if (dict["open"] as? Bool) == true {
                        config.showConfigSheet = true
                    }
                    return
                }
                if let urlStr = (dict["url"] as? String)
                    ?? (dict["apiBaseUrl"] as? String)
                    ?? (dict["baseUrl"] as? String),
                   !urlStr.isEmpty {
                    _ = config.updateBaseURL(urlStr)
                    if (dict["open"] as? Bool) == true {
                        config.showConfigSheet = true
                    }
                    return
                }
            }

            config.showConfigSheet = true
        }
        #endif

        // MARK: - WKUIDelegate

        @available(iOS 15.0, *)
        func webView(
            _ webView: WKWebView,
            requestMediaCapturePermissionFor origin: WKSecurityOrigin,
            initiatedByFrame frame: WKFrameInfo,
            type: WKMediaCaptureType,
            decisionHandler: @escaping @MainActor @Sendable (WKPermissionDecision) -> Void
        ) {
            if frame.isMainFrame,
               origin.`protocol`.lowercased() == MindWeaveSchemeHandler.scheme,
               origin.host.lowercased() == MindWeaveSchemeHandler.appHost {
                if type == .microphone || type == .cameraAndMicrophone {
                    NativeAudioSession.activateForVoiceAndPlayback()
                }
                decisionHandler(.grant)
            } else {
                decisionHandler(.deny)
            }
        }

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            if let url = navigationAction.request.url {
                openExternallyIfSupported(url)
            }
            return nil
        }

        func webView(
            _ webView: WKWebView,
            runJavaScriptAlertPanelWithMessage message: String,
            initiatedByFrame frame: WKFrameInfo,
            completionHandler: @escaping @MainActor @Sendable () -> Void
        ) {
            guard let presenter = topMostViewController() else {
                completionHandler()
                return
            }
            let alert = UIAlertController(title: "心络", message: message, preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "好", style: .default) { _ in
                MainActor.assumeIsolated {
                    completionHandler()
                }
            })
            biometricLock.suppressNextInactiveLock(forSeconds: 4.0)
            presenter.present(alert, animated: true)
        }

        func webView(
            _ webView: WKWebView,
            runJavaScriptConfirmPanelWithMessage message: String,
            initiatedByFrame frame: WKFrameInfo,
            completionHandler: @escaping @MainActor @Sendable (Bool) -> Void
        ) {
            guard let presenter = topMostViewController() else {
                completionHandler(false)
                return
            }
            let alert = UIAlertController(title: "心络", message: message, preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "取消", style: .cancel) { _ in
                MainActor.assumeIsolated {
                    completionHandler(false)
                }
            })
            alert.addAction(UIAlertAction(title: "确定", style: .default) { _ in
                MainActor.assumeIsolated {
                    completionHandler(true)
                }
            })
            biometricLock.suppressNextInactiveLock(forSeconds: 4.0)
            presenter.present(alert, animated: true)
        }

        // MARK: - WKNavigationDelegate (Strict Origin Lock — MW-011)

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void
        ) {
            guard let url = navigationAction.request.url else {
                decisionHandler(.cancel)
                return
            }

            let scheme = url.scheme?.lowercased() ?? ""
            let host = url.host?.lowercased() ?? ""

            // ONLY allow bundled same-origin `mindweave://app/...` and initial `about:blank` inside WKWebView!
            if scheme == MindWeaveSchemeHandler.scheme && host == MindWeaveSchemeHandler.appHost {
                decisionHandler(.allow)
                return
            }
            if url.absoluteString.lowercased() == "about:blank" {
                decisionHandler(.allow)
                return
            }

            // Route 24h crisis hotlines (`tel:`), mail/SMS directly to iOS via UIApplication.shared.open.
            if scheme == "tel" || scheme == "mailto" || scheme == "sms" {
                openExternallyIfSupported(url)
                decisionHandler(.cancel)
                return
            }

            // NEVER load arbitrary http(s) origins inside WKWebView! Route user-tapped external links out.
            if scheme == "https" || scheme == "http" {
                if navigationAction.navigationType == .linkActivated {
                    openExternallyIfSupported(url)
                }
                decisionHandler(.cancel)
                return
            }

            // Fail-closed: cancel all unknown/untrusted schemes (including data:/blob:/file:/javascript:).
            Self.logger.warning("Cancelled disallowed WKWebView navigation with scheme=\(scheme, privacy: .public)")
            decisionHandler(.cancel)
        }

        func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
            isWebAppReady = false
            syncRuntimeGlobals(in: webView)
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            syncRuntimeGlobals(in: webView)
            syncAccessibilityTraits()
            if let mwWebView = webView as? MindWeaveWKWebView {
                mwWebView.enforceUniqueStatusBarScrollProxy()
            }
            if let liftCurtain = pendingPasscodeFallbackLift {
                pendingPasscodeFallbackLift = nil
                liftCurtain()
            }
            // Only flush queued cold-start Home Screen Quick Actions once JS has signaled
            // `mwNativeUI({ action: "ready" })` so ES module listeners are guaranteed mounted (`MW-095`).
            flushPendingShortcutIfNeeded()
        }

        func webView(
            _ webView: WKWebView,
            didFailProvisionalNavigation navigation: WKNavigation!,
            withError error: Error
        ) {
            let nsErr = error as NSError
            if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled {
                return
            }
            Self.logger.error("WKWebView provisional navigation failed: \(error.localizedDescription, privacy: .public)")
            let now = ProcessInfo.processInfo.systemUptime
            recentTerminateUptimes = recentTerminateUptimes.filter { now - $0 < 30.0 }
            recentTerminateUptimes.append(now)
            if recentTerminateUptimes.count <= 2 {
                isWebAppReady = false
                webView.load(URLRequest(url: MindWeaveSchemeHandler.entryURL))
            }
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            let nsErr = error as NSError
            if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled {
                return
            }
            Self.logger.error("WKWebView navigation failed: \(error.localizedDescription, privacy: .public)")
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            isWebAppReady = false
            schemeHandler.cancelAllTasks()
            let now = ProcessInfo.processInfo.systemUptime
            recentTerminateUptimes = recentTerminateUptimes.filter { now - $0 < 30.0 }
            recentTerminateUptimes.append(now)
            if recentTerminateUptimes.count <= 3 {
                webView.load(URLRequest(url: MindWeaveSchemeHandler.entryURL))
            } else {
                Self.logger.error("Suppressed WKWebView reload loop after repeated WebContent terminations.")
            }
        }

        private func openExternallyIfSupported(_ url: URL) {
            guard let scheme = url.scheme?.lowercased() else { return }
            if scheme == "tel" {
                UIApplication.shared.open(url, options: [:]) { [weak self] opened in
                    guard !opened else { return }
                    Task { @MainActor [weak self] in
                        self?.presentDialFallbackAlert(for: url)
                    }
                }
            } else if scheme == "mailto" || scheme == "sms" || scheme == "https" || scheme == "http" {
                UIApplication.shared.open(url, options: [:], completionHandler: nil)
            }
        }

        /// Ensures 24h crisis hotlines (`tel:12356`, `tel:110`, etc.) remain actionable on iPad / Wi-Fi-only devices (`MW-095`).
        private func presentDialFallbackAlert(for url: URL) {
            let rawNumber = (url.absoluteString
                .replacingOccurrences(of: "tel:", with: "", options: [.caseInsensitive, .anchored])
                .removingPercentEncoding ?? url.absoluteString)
                .trimmingCharacters(in: CharacterSet(charactersIn: "/ \t\n\r"))
            guard !rawNumber.isEmpty else { return }
            UIPasteboard.general.string = rawNumber
            guard let presenter = topMostViewController(),
                  !(presenter is UIAlertController) else {
                return
            }
            let alert = UIAlertController(
                title: "求助热线",
                message: "当前设备不支持直接拨号，号码 \(rawNumber) 已复制，请使用手机拨打。",
                preferredStyle: .alert
            )
            alert.addAction(UIAlertAction(title: "好", style: .default))
            biometricLock.suppressNextInactiveLock(forSeconds: 4.0)
            presenter.present(alert, animated: true)
        }
    }
}
