import Foundation
import ImageIO
import os
@preconcurrency import PhotosUI
@preconcurrency import QuickLook
@preconcurrency import SafariServices
import UIKit
import UniformTypeIdentifiers
@preconcurrency import UserNotifications
import WebKit

/// Lightweight QuickLook item wrapping a temporary decrypted image/document URL.
private final class MindWeaveQuickLookItem: NSObject, QLPreviewItem {
    @objc let previewItemURL: URL?
    @objc let previewItemTitle: String?

    init(url: URL, title: String?) {
        self.previewItemURL = url
        self.previewItemTitle = title
        super.init()
    }
}

/// Strictly `Sendable` sole-ownership transfer box for ObjC types/blocks crossing isolation domains.
private struct UncheckedSendableBox<T>: @unchecked Sendable {
    let value: T
}

/// Redirect-blocking delegate ensuring `Authorization` headers on `previewMedia` fetches
/// can never be leaked to a third-party origin via HTTP 3xx redirects (`MW-011`).
private final class NoRedirectSessionDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

/// Strictly `Sendable` thumbnail result decoded off-main via `ImageIO`.
private struct DecodedImagePayload: Sendable {
    let mimeType: String
    let base64: String
    let width: Int
    let height: Int
    let byteLength: Int
}

/// Unified Apple-first-party iOS Native UI Coordinator bridged via `BridgeChannel.nativeUI = "mwNativeUI"`.
///
/// Implements ALL `02g` × `01m` Tier-1 native iOS components under Swift 6.0 `complete` strict concurrency
/// and `IPHONEOS_DEPLOYMENT_TARGET: 16.0`:
/// - `pickPhoto`: Out-of-process `PHPickerViewController` + `ImageIO` `CGImageSourceCreateThumbnailAtIndex`
///   (zero Photos-library prompt, zero 48MP HEIC OOM, blocked on Silver tier).
/// - `previewMedia`: Direct modal `QLPreviewController` (NEVER wrapped in `UINavigationController`,
///   strictly origin-pinned to `config.apiBaseURL` before attaching `Authorization`, protected temp file,
///   official `previewController(_:editingModeFor:) -> .disabled`, blocked on Silver tier).
/// - `openSafari`: `#FCFBF9`-tinted `SFSafariViewController` `.pageSheet` (never hijacks `tel:/mailto:/sms:`).
/// - `showSheet`: Native `UIAlertController` (`.actionSheet`/`.alert`, `.destructive`, iPad popover anchor).
/// - `showContextMenu`: Native action sheet (`<= 3` groups, hides share on Silver, zero double-haptic).
/// - `copySensitive`: Local-only expiring `UIPasteboard` (`localOnly: true`, 300s TTL) for Silver privacy.
/// - `requestNotificationPermission` & `syncReminders`: `UNUserNotificationCenter` (`<= 48` chronological
///   slots, `hiddenPreviewsBodyPlaceholder = "你有一条心络提醒"`, `badge = nil`, `记完了` / `明天再提醒`,
///   real completion-awaited `scheduledCount`, strictly classic `nonisolated` completion-handler delegate methods).
/// - `setIdleTimer`: Guards screen wake during active voice recording.
/// - `setStatusBarStyle`: Dynamically adapts status bar contrast for dark vs light backdrops (`MW-013`).
/// - Every `reqId` carries a deterministic watchdog timeout & error settlement (`MW-048`) so JS Promises never hang.
@MainActor
final class NativeUICoordinator: NSObject,
    @preconcurrency PHPickerViewControllerDelegate,
    @preconcurrency QLPreviewControllerDataSource,
    @preconcurrency QLPreviewControllerDelegate,
    @preconcurrency SFSafariViewControllerDelegate,
    UNUserNotificationCenterDelegate {

    static let porcelainBarTint = UIColor(red: 0.988, green: 0.984, blue: 0.976, alpha: 1.0) // #FCFBF9
    static let warmInkTint = UIColor(red: 0.200, green: 0.173, blue: 0.153, alpha: 1.0)      // #332C27

    private nonisolated static let reminderCategoryID = "MINDWEAVE_REMINDER"
    private nonisolated static let reminderActionDoneID = "MW_ACTION_DONE"
    private nonisolated static let reminderActionSnoozeID = "MW_ACTION_SNOOZE_1D"
    private nonisolated static let reminderPrefix = "mw.rem."
    private nonisolated static let maxScheduledReminders = 48

    private let config: ServerConfigStore
    private weak var biometricLock: BiometricLockManager?
    private weak var appearance: AppAppearanceStore?
    private let emitEvent: @MainActor ([String: Any]) -> Void
    private let onWebAppReady: (@MainActor () -> Void)?

    /// Weak reference to the currently presented native modal; self-heals if UIKit drops or
    /// interactively dismisses presentation (`MW-048`, eliminating permanent `isPresentingModal` deadlocks).
    private weak var activePresentedController: UIViewController?
    private var isPresentingModal: Bool {
        activePresentedController?.presentingViewController != nil
    }

    /// Per-`reqId` watchdog timers guaranteeing every bridged JS Promise settles once (never hangs forever).
    private var pendingRequestTimeouts: [String: Task<Void, Never>] = [:]
    private var pendingRequestTypes: [String: String] = [:]

    // PHPicker state
    private var activePhotoReqId: String?
    private var activePhotoMaxPixelSize: Int = 1600

    // QuickLook state
    private var quickLookItems: [MindWeaveQuickLookItem] = []
    private var quickLookTempDir: URL?
    private var activePreviewReqId: String?

    init(
        config: ServerConfigStore,
        biometricLock: BiometricLockManager,
        appearance: AppAppearanceStore? = nil,
        onWebAppReady: (@MainActor () -> Void)? = nil,
        emitEvent: @escaping @MainActor ([String: Any]) -> Void
    ) {
        self.config = config
        self.biometricLock = biometricLock
        self.appearance = appearance
        self.onWebAppReady = onWebAppReady
        self.emitEvent = emitEvent
        super.init()
        configureNotificationCenter()
    }

    func teardown() {
        UIApplication.shared.isIdleTimerDisabled = false
        for (reqId, task) in pendingRequestTimeouts {
            task.cancel()
            let eventType = pendingRequestTypes[reqId] ?? "nativeUI.error"
            emitEvent([
                "type": eventType,
                "reqId": reqId,
                "ok": false,
                "cancelled": true,
                "error": "coordinator_teardown",
            ])
        }
        pendingRequestTimeouts.removeAll()
        pendingRequestTypes.removeAll()
        activePhotoReqId = nil
        activePreviewReqId = nil
        cleanupQuickLookTempDir()
        activePresentedController = nil
        if UNUserNotificationCenter.current().delegate === self {
            UNUserNotificationCenter.current().delegate = nil
        }
    }

    /// Registers a bounded watchdog timeout for an async `reqId` so JS Promises can NEVER hang indefinitely (`MW-048`).
    private func armRequestWatchdog(
        reqId: String,
        eventType: String,
        timeoutSeconds: Double,
        cancelledOnTimeout: Bool = true
    ) {
        guard !reqId.isEmpty else { return }
        pendingRequestTimeouts[reqId]?.cancel()
        pendingRequestTypes[reqId] = eventType
        let ns = UInt64(max(1.0, timeoutSeconds) * 1_000_000_000.0)
        pendingRequestTimeouts[reqId] = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: ns)
            guard let self, !Task.isCancelled else { return }
            guard self.pendingRequestTimeouts.removeValue(forKey: reqId) != nil else { return }
            self.pendingRequestTypes.removeValue(forKey: reqId)
            if self.activePhotoReqId == reqId {
                self.activePhotoReqId = nil
            }
            if self.activePreviewReqId == reqId {
                self.activePreviewReqId = nil
            }
            var payload: [String: Any] = [
                "type": eventType,
                "reqId": reqId,
                "ok": false,
                "error": "timeout",
            ]
            if cancelledOnTimeout {
                payload["cancelled"] = true
            }
            self.emitEvent(payload)
        }
    }

    /// Settles a tracked `reqId` exactly once, cancelling its watchdog timer.
    private func settleRequest(reqId: String, payload: [String: Any]) {
        if !reqId.isEmpty {
            let hadPending = pendingRequestTimeouts.removeValue(forKey: reqId)
            hadPending?.cancel()
            pendingRequestTypes.removeValue(forKey: reqId)
        }
        emitEvent(payload)
    }

    // MARK: - Unified `mwNativeUI` Bridge Dispatcher

    func handleBridgeMessage(_ body: Any, webView: WKWebView?) {
        guard let dict = body as? [String: Any] else { return }
        let action = ((dict["action"] as? String) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        let reqId = (dict["reqId"] as? String) ?? ""

        switch action {
        case "pickphoto":
            handlePickPhoto(dict, reqId: reqId)
        case "previewmedia":
            handlePreviewMedia(dict, reqId: reqId, webView: webView)
        case "opensafari":
            if let rawURL = dict["url"] as? String, let url = URL(string: rawURL) {
                openSafari(url, reqId: reqId)
            } else if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.safariResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "invalid_url",
                ])
            }
        case "showsheet":
            handleShowSheet(dict, reqId: reqId)
        case "showcontextmenu":
            handleShowContextMenu(dict, reqId: reqId, webView: webView)
        case "copysensitive":
            handleCopySensitive(dict, reqId: reqId)
        case "requestnotificationpermission":
            handleRequestNotificationPermission(reqId: reqId)
        case "syncreminders":
            handleSyncReminders(dict, reqId: reqId)
        case "setidletimer":
            let disabled = (dict["disabled"] as? Bool) ?? false
            UIApplication.shared.isIdleTimerDisabled = disabled
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.idleTimerResult",
                    "reqId": reqId,
                    "ok": true,
                    "disabled": disabled,
                ])
            }
        case "setstatusbarstyle", "setappearance", "settheme":
            let rawStyle = (dict["style"] as? String)
                ?? (dict["theme"] as? String)
                ?? (dict["mode"] as? String)
                ?? "auto"
            let normalizedStyle = rawStyle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let explicitThemeToken = (action == "settheme" || action == "setappearance") && normalizedStyle == "dark"
                ? "darktheme"
                : rawStyle

            if action == "setstatusbarstyle",
               (normalizedStyle == "light" || normalizedStyle == "lightcontent" || normalizedStyle == "white"),
               let webView {
                // Guard against legacy syncNativeStatusBar() requesting white status bar text over light #F5EFE6/#FAF6F0
                // Auth Gate or cream sheets (`Part II #6`); only honor white status bar when evening theme or a genuine
                // dark lightbox / dark hero photo backdrop (with Auth Gate closed) is active.
                let probeJS = """
                (function(){
                  var doc = document.documentElement;
                  if (doc && doc.dataset && doc.dataset.lighting === 'evening') { return 'evening'; }
                  var auth = document.getElementById('authGateOverlay');
                  if (auth && auth.classList.contains('is-open')) { return 'light_surface'; }
                  var lb = document.getElementById('lightboxOverlay');
                  var tk = document.getElementById('mwTicketModal');
                  if ((lb && lb.classList.contains('is-open')) || (tk && tk.classList.contains('is-open'))) { return 'dark_backdrop'; }
                  if (doc && doc.dataset && doc.dataset.hasPhoto === 'true' && doc.dataset.photoLuma !== 'bright') { return 'dark_backdrop'; }
                  return 'light_surface';
                })();
                """
                if !reqId.isEmpty {
                    armRequestWatchdog(
                        reqId: reqId,
                        eventType: "nativeUI.statusBarResult",
                        timeoutSeconds: 4.0,
                        cancelledOnTimeout: false
                    )
                }
                webView.evaluateJavaScript(probeJS) { [weak self] res, _ in
                    let verdict = (res as? String) ?? "light_surface"
                    Task { @MainActor [weak self] in
                        guard let self else { return }
                        let applied: String
                        switch verdict {
                        case "evening":
                            applied = self.appearance?.applyStatusBarStyle("evening") ?? "light"
                        case "dark_backdrop":
                            applied = self.appearance?.applyStatusBarStyle("light", allowStatusBarOnlyDarkOverride: true) ?? "light"
                        default:
                            applied = self.appearance?.applyStatusBarStyle("dark") ?? "dark"
                        }
                        if !reqId.isEmpty {
                            self.settleRequest(reqId: reqId, payload: [
                                "type": "nativeUI.statusBarResult",
                                "reqId": reqId,
                                "ok": true,
                                "style": applied,
                            ])
                        }
                    }
                }
            } else {
                let applied = appearance?.applyStatusBarStyle(explicitThemeToken) ?? "dark"
                if !reqId.isEmpty {
                    settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.statusBarResult",
                        "reqId": reqId,
                        "ok": true,
                        "style": applied,
                    ])
                }
            }
        case "purgelocaldata":
            let deleted = NativeAudioStore.shared.purgeAllLocalAudio()
            cleanupQuickLookTempDir()
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.purgeResult",
                    "reqId": reqId,
                    "ok": true,
                    "deletedCount": deleted,
                ])
            }
        case "ready":
            onWebAppReady?()
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.readyResult",
                    "reqId": reqId,
                    "ok": true,
                ])
            }
        default:
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.error",
                    "reqId": reqId,
                    "ok": false,
                    "error": "unsupported_action",
                ])
            }
        }
    }

    /// Purges temporary QuickLook preview directories without tearing down active observers.
    func purgeTransientCaches() {
        cleanupQuickLookTempDir()
    }

    // MARK: - 1. Native Photo Picker (`PHPickerViewController` + `ImageIO` Zero-OOM)

    /// Silver Shield blocks lifestyle/portrait photos, while explicitly permitting
    /// `purpose == "silver_evidence"` for boundary evidence screenshot archival (no `tier: "crystal"` spoofing!).
    nonisolated static func allowsPhotoPicker(tier: String, purpose: String?) -> Bool {
        let normalizedTier = tier.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let normalizedPurpose = (purpose ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if normalizedTier == "silver" {
            return normalizedPurpose == "silver_evidence"
        }
        return true
    }

    private func handlePickPhoto(_ dict: [String: Any], reqId: String) {
        let tier = ((dict["tier"] as? String) ?? "").lowercased()
        let purpose = dict["purpose"] as? String
        if !Self.allowsPhotoPicker(tier: tier, purpose: purpose) {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.photoResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": false,
                "images": [],
                "error": "银箭边界模式不展示或附加照片",
            ])
            return
        }

        guard !isPresentingModal,
              let presenter = topMostViewController(),
              presenter.presentedViewController == nil else {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.photoResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": true,
                "images": [],
                "error": "当前已有原生面板正在展示",
            ])
            return
        }

        let rawCount = (dict["maxCount"] as? NSNumber)?.intValue ?? 1
        let maxCount = max(1, min(9, rawCount))
        let rawMaxDim = (dict["maxPixelSize"] as? NSNumber)?.intValue ?? 1600
        let maxPixelSize = max(256, min(2400, rawMaxDim))

        var pickerConfig = PHPickerConfiguration()
        pickerConfig.filter = .images
        pickerConfig.selectionLimit = maxCount
        pickerConfig.preferredAssetRepresentationMode = .compatible
        pickerConfig.selection = .ordered

        let picker = PHPickerViewController(configuration: pickerConfig)
        picker.delegate = self

        activePhotoReqId = reqId
        activePhotoMaxPixelSize = maxPixelSize
        activePresentedController = picker
        armRequestWatchdog(reqId: reqId, eventType: "nativeUI.photoResult", timeoutSeconds: 170.0)
        biometricLock?.suppressNextInactiveLock(forSeconds: 2.0)
        presenter.present(picker, animated: true)
    }

    func picker(_ picker: PHPickerViewController, didFinishPicking results: [PHPickerResult]) {
        let reqId = activePhotoReqId ?? ""
        let maxDim = activePhotoMaxPixelSize
        activePhotoReqId = nil

        // Extract Sendable boxes BEFORE dismissing so neither `[PHPickerResult]` nor `[NSItemProvider]`
        // ever crosses into escaping/concurrent closures under Swift 6.0 `complete` concurrency!
        let providerBoxes = results.map { UncheckedSendableBox(value: $0.itemProvider) }

        picker.dismiss(animated: true) { [weak self] in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.activePresentedController = nil

                guard !providerBoxes.isEmpty else {
                    self.settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.photoResult",
                        "reqId": reqId,
                        "ok": true,
                        "cancelled": true,
                        "images": [],
                    ])
                    return
                }

                // Decode strictly via `loadFileRepresentation` + `ImageIO` (`CGImageSourceCreateThumbnailAtIndex`)
                // — NEVER `loadObject(ofClass: UIImage.self)`!
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let decoded = await self.downsampleProviders(providerBoxes, maxPixelSize: maxDim)
                    let payloadImages: [[String: Any]] = decoded.map { img in
                        [
                            "mimeType": img.mimeType,
                            "base64": img.base64,
                            "width": img.width,
                            "height": img.height,
                            "byteLength": img.byteLength,
                        ]
                    }
                    self.settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.photoResult",
                        "reqId": reqId,
                        "ok": !payloadImages.isEmpty,
                        "cancelled": false,
                        "images": payloadImages,
                    ])
                }
            }
        }
    }

    private func downsampleProviders(
        _ providerBoxes: [UncheckedSendableBox<NSItemProvider>],
        maxPixelSize: Int
    ) async -> [DecodedImagePayload] {
        var out: [DecodedImagePayload] = []
        for box in providerBoxes {
            guard box.value.hasItemConformingToTypeIdentifier(UTType.image.identifier) else {
                continue
            }
            if let fileData = await Self.loadImageFileData(from: box),
               let thumb = await Task.detached(priority: .userInitiated, operation: {
                   Self.makeThumbnailJPEG(from: fileData, maxPixelSize: maxPixelSize)
               }).value {
                out.append(thumb)
            }
        }
        return out
    }

    private static func loadImageFileData(from box: UncheckedSendableBox<NSItemProvider>) async -> Data? {
        await withCheckedContinuation { continuation in
            box.value.loadFileRepresentation(forTypeIdentifier: UTType.image.identifier) { url, _ in
                // CRITICAL: Copy bytes synchronously BEFORE closure returns (iOS deletes `url` immediately after!)
                guard let url else {
                    continuation.resume(returning: nil)
                    return
                }
                let data = try? Data(contentsOf: url, options: [.mappedIfSafe])
                continuation.resume(returning: data)
            }
        }
    }

    nonisolated private static func makeThumbnailJPEG(
        from data: Data,
        maxPixelSize: Int
    ) -> DecodedImagePayload? {
        guard let source = CGImageSourceCreateWithData(data as CFData, nil) else {
            return nil
        }
        let thumbOptions: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceShouldCacheImmediately: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: maxPixelSize,
        ]
        guard let cgImage = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbOptions as CFDictionary) else {
            return nil
        }
        let destData = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(
            destData as CFMutableData,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            return nil
        }
        let encodeOptions: [CFString: Any] = [
            kCGImageDestinationLossyCompressionQuality: 0.82,
        ]
        CGImageDestinationAddImage(destination, cgImage, encodeOptions as CFDictionary)
        guard CGImageDestinationFinalize(destination) else {
            return nil
        }
        let jpegBytes = destData as Data
        return DecodedImagePayload(
            mimeType: "image/jpeg",
            base64: jpegBytes.base64EncodedString(),
            width: cgImage.width,
            height: cgImage.height,
            byteLength: jpegBytes.count
        )
    }

    // MARK: - 2. Native Full-Screen Media Lightbox (`QLPreviewController` + Live Text OCR)

    private func handlePreviewMedia(_ dict: [String: Any], reqId: String, webView: WKWebView?) {
        let tier = ((dict["tier"] as? String) ?? "").lowercased()
        if tier == "silver" {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.previewResult",
                "reqId": reqId,
                "ok": false,
                "error": "银箭边界模式不展示照片预览",
            ])
            return
        }

        guard !isPresentingModal else {
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.previewResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "modal_busy",
                ])
            }
            return
        }
        let rawURL = ((dict["url"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let title = (dict["title"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawURL.isEmpty else {
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.previewResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "empty_url",
                ])
            }
            return
        }

        let allowedBaseURL = config.apiBaseURL
        guard let targetURL = resolveAuthenticatedMediaURL(rawURL, allowedBaseURL: allowedBaseURL) else {
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.previewResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "disallowed_media_origin",
                ])
            }
            return
        }

        let authHeader = (dict["authorization"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        activePreviewReqId = reqId
        armRequestWatchdog(
            reqId: reqId,
            eventType: "nativeUI.previewResult",
            timeoutSeconds: 28.0,
            cancelledOnTimeout: false
        )

        Task { @MainActor [weak self] in
            guard let self else { return }
            let fetched = await Self.fetchMediaToTempFile(
                url: targetURL,
                allowedBaseURL: allowedBaseURL,
                authorization: authHeader,
                fallbackTitle: title
            )
            guard let (tempDir, localFileURL) = fetched,
                  !self.isPresentingModal,
                  let presenter = topMostViewController(),
                  presenter.presentedViewController == nil else {
                if let (tempDir, _) = fetched {
                    try? FileManager.default.removeItem(at: tempDir)
                }
                self.activePreviewReqId = nil
                self.settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.previewResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "fetch_or_present_failed",
                ])
                return
            }

            self.cleanupQuickLookTempDir()
            self.quickLookTempDir = tempDir
            self.quickLookItems = [
                MindWeaveQuickLookItem(url: localFileURL, title: (title?.isEmpty == false) ? title : "手帐照片"),
            ]

            // Present `QLPreviewController` DIRECTLY modally — NEVER wrap in UINavigationController!
            let previewController = QLPreviewController()
            previewController.dataSource = self
            previewController.delegate = self
            previewController.currentPreviewItemIndex = 0
            previewController.modalPresentationStyle = .fullScreen

            self.activePresentedController = previewController
            self.biometricLock?.suppressNextInactiveLock(forSeconds: 2.0)
            presenter.present(previewController, animated: true) { [weak self] in
                MainActor.assumeIsolated {
                    self?.settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.previewResult",
                        "reqId": reqId,
                        "ok": true,
                    ])
                }
            }
        }
    }

    nonisolated private static func effectivePort(for url: URL) -> Int? {
        if let port = url.port {
            return port
        }
        switch url.scheme?.lowercased() {
        case "https": return 443
        case "http": return 80
        default: return nil
        }
    }

    /// Strictly verifies `url` matches the exact `(scheme, host, port)` of the configured API base
    /// origin (`MWDefaultAPIBaseURL` in Release, requiring HTTPS) before attaching any Bearer token (`MW-011`).
    nonisolated static func isAllowedMediaOrigin(_ url: URL, allowedBaseURL: URL) -> Bool {
        guard let scheme = url.scheme?.lowercased(),
              let baseScheme = allowedBaseURL.scheme?.lowercased(),
              scheme == baseScheme,
              let host = url.host?.lowercased(),
              let baseHost = allowedBaseURL.host?.lowercased(),
              !host.isEmpty,
              host == baseHost,
              effectivePort(for: url) == effectivePort(for: allowedBaseURL) else {
            return false
        }
        #if !DEBUG
        guard scheme == "https" else { return false }
        #endif
        return true
    }

    private func resolveAuthenticatedMediaURL(_ raw: String, allowedBaseURL: URL) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !trimmed.hasPrefix("//") else {
            return nil
        }
        let lower = trimmed.lowercased()
        let appPrefix = "\(MindWeaveSchemeHandler.scheme)://\(MindWeaveSchemeHandler.appHost)/"
        let resolved: URL?
        if lower.hasPrefix(appPrefix) {
            let suffix = String(trimmed.dropFirst("\(MindWeaveSchemeHandler.scheme)://\(MindWeaveSchemeHandler.appHost)".count))
            resolved = URL(string: suffix, relativeTo: allowedBaseURL)?.absoluteURL
        } else if trimmed.hasPrefix("/") {
            resolved = URL(string: trimmed, relativeTo: allowedBaseURL)?.absoluteURL
        } else if lower.hasPrefix("https://") || lower.hasPrefix("http://") {
            resolved = URL(string: trimmed)
        } else {
            return nil
        }
        guard let resolved, Self.isAllowedMediaOrigin(resolved, allowedBaseURL: allowedBaseURL) else {
            return nil
        }
        return resolved
    }

    nonisolated private static func fetchMediaToTempFile(
        url: URL,
        allowedBaseURL: URL,
        authorization: String?,
        fallbackTitle: String?
    ) async -> (URL, URL)? {
        // Defense-in-depth: refuse any request whose origin does not strictly match `allowedBaseURL`.
        guard isAllowedMediaOrigin(url, allowedBaseURL: allowedBaseURL) else {
            return nil
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        if let authorization, !authorization.isEmpty {
            req.setValue(authorization, forHTTPHeaderField: "Authorization")
        }

        let sessionConfig = URLSessionConfiguration.ephemeral
        sessionConfig.httpShouldSetCookies = false
        sessionConfig.requestCachePolicy = .reloadIgnoringLocalCacheData
        sessionConfig.timeoutIntervalForRequest = 30
        let redirectGuard = NoRedirectSessionDelegate()
        let session = URLSession(configuration: sessionConfig, delegate: redirectGuard, delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }

        var tempDir: URL?
        do {
            let (data, response) = try await session.data(for: req)
            guard let http = response as? HTTPURLResponse,
                  (200...299).contains(http.statusCode),
                  !data.isEmpty else {
                return nil
            }
            let mime = (http.value(forHTTPHeaderField: "Content-Type") ?? "").lowercased()
            let ext: String
            if mime.contains("png") {
                ext = "png"
            } else if mime.contains("webp") {
                ext = "webp"
            } else if mime.contains("heic") || mime.contains("heif") {
                ext = "heic"
            } else if mime.contains("pdf") {
                ext = "pdf"
            } else {
                ext = "jpg"
            }
            let dir = FileManager.default.temporaryDirectory
                .appendingPathComponent("mw-ql-\(UUID().uuidString)", isDirectory: true)
            try FileManager.default.createDirectory(
                at: dir,
                withIntermediateDirectories: true,
                attributes: [.protectionKey: FileProtectionType.complete]
            )
            tempDir = dir
            var mutableDir = dir
            var dirValues = URLResourceValues()
            dirValues.isExcludedFromBackup = true
            try? mutableDir.setResourceValues(dirValues)

            let baseName = (fallbackTitle?.isEmpty == false ? "preview" : "photo")
            let localURL = dir.appendingPathComponent("\(baseName).\(ext)")
            try data.write(to: localURL, options: [.atomic, .completeFileProtection])
            try? FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.complete],
                ofItemAtPath: localURL.path
            )
            var mutableFile = localURL
            var fileValues = URLResourceValues()
            fileValues.isExcludedFromBackup = true
            try? mutableFile.setResourceValues(fileValues)
            return (dir, localURL)
        } catch {
            if let tempDir {
                try? FileManager.default.removeItem(at: tempDir)
            }
            return nil
        }
    }

    private func cleanupQuickLookTempDir() {
        if let dir = quickLookTempDir {
            try? FileManager.default.removeItem(at: dir)
            quickLookTempDir = nil
        }
        quickLookItems.removeAll()
    }

    func numberOfPreviewItems(in controller: QLPreviewController) -> Int {
        quickLookItems.count
    }

    func previewController(_ controller: QLPreviewController, previewItemAt index: Int) -> any QLPreviewItem {
        quickLookItems[index]
    }

    func previewController(
        _ controller: QLPreviewController,
        editingModeFor previewItem: any QLPreviewItem
    ) -> QLPreviewItemEditingMode {
        .disabled
    }

    func previewControllerDidDismiss(_ controller: QLPreviewController) {
        activePresentedController = nil
        cleanupQuickLookTempDir()
        activePreviewReqId = nil
    }

    // MARK: - 3. In-App Porcelain Safari Sheet (`SFSafariViewController`)

    func openSafari(_ url: URL, reqId: String = "") {
        guard let scheme = url.scheme?.lowercased() else {
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.safariResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "invalid_url",
                ])
            }
            return
        }
        guard scheme == "http" || scheme == "https" else {
            if scheme == "tel" || scheme == "mailto" || scheme == "sms" {
                armRequestWatchdog(
                    reqId: reqId,
                    eventType: "nativeUI.safariResult",
                    timeoutSeconds: 8.0,
                    cancelledOnTimeout: false
                )
                UIApplication.shared.open(url, options: [:]) { [weak self] opened in
                    guard !reqId.isEmpty else { return }
                    Task { @MainActor [weak self] in
                        self?.settleRequest(reqId: reqId, payload: [
                            "type": "nativeUI.safariResult",
                            "reqId": reqId,
                            "ok": opened,
                        ])
                    }
                }
            } else if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.safariResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "unsupported_scheme",
                ])
            }
            return
        }
        guard !isPresentingModal,
              let presenter = topMostViewController(),
              presenter.presentedViewController == nil else {
            if !reqId.isEmpty {
                settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.safariResult",
                    "reqId": reqId,
                    "ok": false,
                    "error": "modal_busy",
                ])
            }
            return
        }
        let safariConfig = SFSafariViewController.Configuration()
        safariConfig.entersReaderIfAvailable = false
        safariConfig.barCollapsingEnabled = true

        let safariVC = SFSafariViewController(url: url, configuration: safariConfig)
        safariVC.delegate = self
        safariVC.preferredBarTintColor = Self.porcelainBarTint
        safariVC.preferredControlTintColor = Self.warmInkTint
        safariVC.dismissButtonStyle = .close
        safariVC.modalPresentationStyle = .pageSheet

        activePresentedController = safariVC
        armRequestWatchdog(
            reqId: reqId,
            eventType: "nativeUI.safariResult",
            timeoutSeconds: 8.0,
            cancelledOnTimeout: false
        )
        biometricLock?.suppressNextInactiveLock(forSeconds: 2.0)
        presenter.present(safariVC, animated: true) { [weak self] in
            MainActor.assumeIsolated {
                guard let self, !reqId.isEmpty else { return }
                self.settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.safariResult",
                    "reqId": reqId,
                    "ok": true,
                ])
            }
        }
    }

    func safariViewControllerDidFinish(_ controller: SFSafariViewController) {
        if activePresentedController === controller {
            activePresentedController = nil
        }
    }

    // MARK: - 4. Native Action Sheets & Destructive Confirms (`UIAlertController`)

    private func handleShowSheet(_ dict: [String: Any], reqId: String) {
        guard !isPresentingModal,
              let presenter = topMostViewController(),
              presenter.presentedViewController == nil else {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.sheetResult",
                "reqId": reqId,
                "selectedId": NSNull(),
                "cancelled": true,
            ])
            return
        }

        let styleRaw = ((dict["style"] as? String) ?? "actionSheet").lowercased()
        let preferredStyle: UIAlertController.Style = (styleRaw == "alert") ? .alert : .actionSheet
        let title = (dict["title"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let message = (dict["message"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawItems = (dict["items"] as? [[String: Any]]) ?? []

        let alert = UIAlertController(
            title: (title?.isEmpty == false) ? title : nil,
            message: (message?.isEmpty == false) ? message : nil,
            preferredStyle: preferredStyle
        )

        var hasCancel = false
        for item in rawItems {
            let itemId = (item["id"] as? String) ?? ""
            let label = ((item["label"] as? String) ?? (item["title"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            guard !label.isEmpty else { continue }
            let role = ((item["role"] as? String) ?? "default").lowercased()
            let actionStyle: UIAlertAction.Style
            switch role {
            case "destructive":
                actionStyle = .destructive
            case "cancel":
                actionStyle = .cancel
                hasCancel = true
            default:
                actionStyle = .default
            }
            alert.addAction(UIAlertAction(title: label, style: actionStyle) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    self.activePresentedController = nil
                    self.settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.sheetResult",
                        "reqId": reqId,
                        "selectedId": actionStyle == .cancel ? NSNull() : itemId,
                        "cancelled": actionStyle == .cancel,
                    ])
                }
            })
        }

        if !hasCancel {
            alert.addAction(UIAlertAction(title: "取消", style: .cancel) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    self.activePresentedController = nil
                    self.settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.sheetResult",
                        "reqId": reqId,
                        "selectedId": NSNull(),
                        "cancelled": true,
                    ])
                }
            })
        }

        if let popover = alert.popoverPresentationController {
            popover.sourceView = presenter.view
            popover.sourceRect = CGRect(
                x: presenter.view.bounds.midX,
                y: max(presenter.view.bounds.maxY - 88, presenter.view.bounds.midY),
                width: 1,
                height: 1
            )
            popover.permittedArrowDirections = []
        }

        activePresentedController = alert
        armRequestWatchdog(reqId: reqId, eventType: "nativeUI.sheetResult", timeoutSeconds: 170.0)
        biometricLock?.suppressNextInactiveLock(forSeconds: 2.0)
        presenter.present(alert, animated: true)
    }

    // MARK: - 5. Native Context Menu (Action Sheet w/ Silver Share-Hidden Filtering)

    private func handleShowContextMenu(_ dict: [String: Any], reqId: String, webView: WKWebView?) {
        let tier = ((dict["tier"] as? String) ?? "").lowercased()
        let isSilver = (tier == "silver")
        let rawItems = (dict["items"] as? [[String: Any]]) ?? []

        let sheetItems: [[String: Any]] = rawItems.compactMap { item in
            let itemId = (item["id"] as? String) ?? ""
            let label = ((item["label"] as? String) ?? (item["title"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            guard !itemId.isEmpty, !label.isEmpty else { return nil }
            let group = ((item["group"] as? String) ?? "").lowercased()
            if isSilver && (itemId.lowercased().contains("share") || group == "share") {
                return nil
            }
            return item
        }

        guard !sheetItems.isEmpty else {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.contextMenuResult",
                "reqId": reqId,
                "selectedId": NSNull(),
                "cancelled": true,
            ])
            return
        }

        var sheetDict: [String: Any] = [
            "style": "actionSheet",
            "items": sheetItems,
        ]
        if let previewText = (dict["previewText"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
           !previewText.isEmpty {
            sheetDict["message"] = String(previewText.prefix(80))
        }
        handleShowSheetForContextMenu(sheetDict, reqId: reqId)
    }

    private func handleShowSheetForContextMenu(_ dict: [String: Any], reqId: String) {
        guard !isPresentingModal,
              let presenter = topMostViewController(),
              presenter.presentedViewController == nil else {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.contextMenuResult",
                "reqId": reqId,
                "selectedId": NSNull(),
                "cancelled": true,
            ])
            return
        }
        let message = dict["message"] as? String
        let rawItems = (dict["items"] as? [[String: Any]]) ?? []
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .actionSheet)
        for item in rawItems {
            let itemId = (item["id"] as? String) ?? ""
            let label = ((item["label"] as? String) ?? (item["title"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            guard !itemId.isEmpty, !label.isEmpty else { continue }
            let role = ((item["role"] as? String) ?? "default").lowercased()
            let style: UIAlertAction.Style = (role == "destructive") ? .destructive : .default
            alert.addAction(UIAlertAction(title: label, style: style) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    self.activePresentedController = nil
                    self.settleRequest(reqId: reqId, payload: [
                        "type": "nativeUI.contextMenuResult",
                        "reqId": reqId,
                        "selectedId": itemId,
                        "cancelled": false,
                    ])
                }
            })
        }
        alert.addAction(UIAlertAction(title: "取消", style: .cancel) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.activePresentedController = nil
                self.settleRequest(reqId: reqId, payload: [
                    "type": "nativeUI.contextMenuResult",
                    "reqId": reqId,
                    "selectedId": NSNull(),
                    "cancelled": true,
                ])
            }
        })
        if let popover = alert.popoverPresentationController {
            popover.sourceView = presenter.view
            popover.sourceRect = CGRect(
                x: presenter.view.bounds.midX,
                y: max(presenter.view.bounds.maxY - 88, presenter.view.bounds.midY),
                width: 1,
                height: 1
            )
            popover.permittedArrowDirections = []
        }
        activePresentedController = alert
        armRequestWatchdog(reqId: reqId, eventType: "nativeUI.contextMenuResult", timeoutSeconds: 170.0)
        biometricLock?.suppressNextInactiveLock(forSeconds: 2.0)
        presenter.present(alert, animated: true)
    }

    // MARK: - 6. Local-Only Expiring Sensitive Copy (Silver Privacy — 5 min TTL)

    private func handleCopySensitive(_ dict: [String: Any], reqId: String) {
        let text = ((dict["text"] as? String) ?? (dict["value"] as? String) ?? "")
        let ttlSeconds = (dict["ttlSeconds"] as? NSNumber)?.doubleValue ?? 300.0
        let item: [String: Any] = [UTType.utf8PlainText.identifier: text]
        let options: [UIPasteboard.OptionsKey: Any] = [
            .localOnly: true,
            .expirationDate: Date().addingTimeInterval(max(15.0, min(600.0, ttlSeconds))),
        ]
        UIPasteboard.general.setItems([item], options: options)
        if !reqId.isEmpty {
            settleRequest(reqId: reqId, payload: [
                "type": "nativeUI.copyResult",
                "reqId": reqId,
                "ok": true,
                "localOnly": true,
            ])
        }
    }

    // MARK: - 7. Calm Local Reminders (`UNUserNotificationCenter` — iOS 26.6 Crash-Proof!)

    private func configureNotificationCenter() {
        let center = UNUserNotificationCenter.current()
        center.delegate = self

        let doneAction = UNNotificationAction(
            identifier: Self.reminderActionDoneID,
            title: "记完了",
            options: [],
            icon: UNNotificationActionIcon(systemImageName: "checkmark.circle")
        )
        let snoozeAction = UNNotificationAction(
            identifier: Self.reminderActionSnoozeID,
            title: "明天再提醒",
            options: [],
            icon: UNNotificationActionIcon(systemImageName: "clock.arrow.circlepath")
        )
        let category = UNNotificationCategory(
            identifier: Self.reminderCategoryID,
            actions: [doneAction, snoozeAction],
            intentIdentifiers: [],
            hiddenPreviewsBodyPlaceholder: "你有一条心络提醒",
            options: []
        )
        center.setNotificationCategories([category])
    }

    private func handleRequestNotificationPermission(reqId: String) {
        let center = UNUserNotificationCenter.current()
        armRequestWatchdog(
            reqId: reqId,
            eventType: "nativeUI.remindersResult",
            timeoutSeconds: 40.0,
            cancelledOnTimeout: false
        )
        biometricLock?.suppressNextInactiveLock(forSeconds: 2.0)
        center.requestAuthorization(options: [.alert, .sound]) { [weak self] granted, error in
            let errMsg = error?.localizedDescription
            DispatchQueue.main.async {
                MainActor.assumeIsolated {
                    var payload: [String: Any] = [
                        "type": "nativeUI.remindersResult",
                        "reqId": reqId,
                        "ok": true,
                        "authorized": granted,
                    ]
                    if let errMsg, !errMsg.isEmpty {
                        payload["error"] = errMsg
                    }
                    self?.settleRequest(reqId: reqId, payload: payload)
                }
            }
        }
    }

    private func handleSyncReminders(_ dict: [String: Any], reqId: String) {
        let rawItems = (dict["items"] as? [[String: Any]]) ?? []
        armRequestWatchdog(
            reqId: reqId,
            eventType: "nativeUI.remindersResult",
            timeoutSeconds: 10.0,
            cancelledOnTimeout: false
        )

        // Parse & sort upcoming reminders chronologically, capping at <= 48 slots (iOS 64-slot OS cap).
        struct ParsedReminder: Sendable {
            let id: String
            let personId: String
            let title: String
            let body: String
            let fireDate: Date
            let isSilver: Bool
        }

        let isoFrac = ISO8601DateFormatter()
        isoFrac.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let isoPlain = ISO8601DateFormatter()
        isoPlain.formatOptions = [.withInternetDateTime]

        let now = Date()
        var parsed: [ParsedReminder] = []
        for item in rawItems {
            let remId = ((item["id"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let personId = ((item["personId"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let title = ((item["title"] as? String) ?? "心络 · 重要提醒").trimmingCharacters(in: .whitespacesAndNewlines)
            let body = ((item["body"] as? String) ?? title).trimmingCharacters(in: .whitespacesAndNewlines)
            let fireStr = ((item["fireAtIso"] as? String) ?? (item["nextFireAt"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let tier = ((item["tier"] as? String) ?? "").lowercased()
            guard !remId.isEmpty,
                  let fireDate = isoFrac.date(from: fireStr) ?? isoPlain.date(from: fireStr),
                  fireDate > now else {
                continue
            }
            parsed.append(
                ParsedReminder(
                    id: remId,
                    personId: personId,
                    title: title,
                    body: body,
                    fireDate: fireDate,
                    isSilver: tier == "silver"
                )
            )
        }
        parsed.sort { $0.fireDate < $1.fireDate }
        let capped = Array(parsed.prefix(Self.maxScheduledReminders))

        UNUserNotificationCenter.current().getNotificationSettings { [weak self] settings in
            let authorized = (settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional)
            guard authorized else {
                DispatchQueue.main.async {
                    MainActor.assumeIsolated {
                        self?.settleRequest(reqId: reqId, payload: [
                            "type": "nativeUI.remindersResult",
                            "reqId": reqId,
                            "ok": true,
                            "authorized": false,
                            "scheduledCount": 0,
                        ])
                    }
                }
                return
            }

            UNUserNotificationCenter.current().getPendingNotificationRequests { existing in
                let activeCenter = UNUserNotificationCenter.current()
                let staleIds = existing
                    .map(\.identifier)
                    .filter { $0.hasPrefix(Self.reminderPrefix) }
                if !staleIds.isEmpty {
                    activeCenter.removePendingNotificationRequests(withIdentifiers: staleIds)
                }

                // Await EVERY `UNUserNotificationCenter.add` completion so `scheduledCount` is truthful (`MW-048`)!
                struct ReminderScheduleCounts: Sendable {
                    var scheduled: Int = 0
                    var failed: Int = 0
                }
                let group = DispatchGroup()
                let countsLock = OSAllocatedUnfairLock<ReminderScheduleCounts>(
                    initialState: ReminderScheduleCounts()
                )
                let calendar = Calendar.current
                for rem in capped {
                    let content = UNMutableNotificationContent()
                    content.title = rem.isSilver ? "心络 · 今日有一条重要提醒" : rem.title
                    content.body = rem.isSilver ? "你有一条心络提醒" : rem.body
                    content.sound = .default
                    content.badge = nil // Zero red-badge guilt!
                    content.categoryIdentifier = Self.reminderCategoryID
                    content.interruptionLevel = .active
                    content.userInfo = [
                        "reminderId": rem.id,
                        "personId": rem.personId,
                    ]

                    let comps = calendar.dateComponents(
                        [.year, .month, .day, .hour, .minute, .second],
                        from: rem.fireDate
                    )
                    let trigger = UNCalendarNotificationTrigger(dateMatching: comps, repeats: false)
                    let request = UNNotificationRequest(
                        identifier: "\(Self.reminderPrefix)\(rem.id)",
                        content: content,
                        trigger: trigger
                    )
                    group.enter()
                    activeCenter.add(request) { error in
                        countsLock.withLock { counts in
                            if error == nil {
                                counts.scheduled += 1
                            } else {
                                counts.failed += 1
                            }
                        }
                        group.leave()
                    }
                }

                group.notify(queue: .main) {
                    let finalCounts = countsLock.withLock { $0 }
                    MainActor.assumeIsolated {
                        self?.settleRequest(reqId: reqId, payload: [
                            "type": "nativeUI.remindersResult",
                            "reqId": reqId,
                            "ok": true,
                            "authorized": true,
                            "scheduledCount": finalCounts.scheduled,
                            "failedCount": finalCounts.failed,
                        ])
                    }
                }
            }
        }
    }

    // CRITICAL iOS 26.6 / Swift 6.0 CRASH PREVENTION:
    // ALWAYS implement ONLY the classic `nonisolated` completion-handler delegate methods
    // dispatching `completionHandler` on `DispatchQueue.main.async` — NEVER `async` overloads!
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        let finishBox = UncheckedSendableBox(value: completionHandler)
        DispatchQueue.main.async {
            finishBox.value([.banner, .list, .sound])
        }
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let userInfo = response.notification.request.content.userInfo
        let reminderId = (userInfo["reminderId"] as? String) ?? ""
        let personId = (userInfo["personId"] as? String) ?? ""
        let actionId = response.actionIdentifier
        let originalTitle = response.notification.request.content.title
        let originalBody = response.notification.request.content.body

        if actionId == Self.reminderActionSnoozeID, !reminderId.isEmpty {
            let content = UNMutableNotificationContent()
            content.title = originalTitle
            content.body = originalBody
            content.sound = .default
            content.badge = nil
            content.categoryIdentifier = Self.reminderCategoryID
            content.interruptionLevel = .active
            content.userInfo = ["reminderId": reminderId, "personId": personId]
            let trigger = UNTimeIntervalNotificationTrigger(timeInterval: 86_400, repeats: false)
            let req = UNNotificationRequest(
                identifier: "\(Self.reminderPrefix)\(reminderId).snooze",
                content: content,
                trigger: trigger
            )
            center.add(req, withCompletionHandler: nil)
        }

        let finishBox = UncheckedSendableBox(value: completionHandler)
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                self?.handleNotificationInteraction(
                    actionId: actionId,
                    reminderId: reminderId,
                    personId: personId
                )
            }
            finishBox.value()
        }
    }

    private func handleNotificationInteraction(actionId: String, reminderId: String, personId: String) {
        let eventType = (actionId == UNNotificationDefaultActionIdentifier)
            ? "notification.opened"
            : "notification.action"
        emitEvent([
            "type": eventType,
            "actionId": actionId,
            "reminderId": reminderId,
            "personId": personId,
        ])
    }
}
