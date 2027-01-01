import Combine
import Foundation
import SwiftUI
import UIKit

/// Thread-safe lock-backed value container so configuration state can be read
/// safely from any isolation domain without Swift 6 concurrency violations.
final class LockedValue<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: T

    init(_ value: T) {
        self.value = value
    }

    func get() -> T {
        lock.lock()
        defer { lock.unlock() }
        return value
    }

    func set(_ newValue: T) {
        lock.lock()
        value = newValue
        lock.unlock()
    }
}

/// Persists and broadcasts the active MindWeave API backend URL and (in Debug builds only)
/// sheet presentation state. Release IPAs always use `MWDefaultAPIBaseURL` and purge any
/// stale UserDefaults server overrides so end users are never exposed to raw backend URLs.
@MainActor
final class ServerConfigStore: ObservableObject {
    static let storageKey = "app.mindweave.apiBaseURL"
    static let fallbackBaseURLString = "https://api.mindweave.app"
    private static let legacyPlaceholderURLString = "https://mindweave-backend.run.app"

    /// Build-time default URL from Info.plist (`MWDefaultAPIBaseURL`), falling back to canonical production API.
    static var defaultBaseURLString: String {
        if let configured = Bundle.main.object(forInfoDictionaryKey: "MWDefaultAPIBaseURL") as? String,
           let normalized = normalizeURLString(configured) {
            return normalized
        }
        return fallbackBaseURLString
    }

    /// Validates and canonicalizes an HTTP(S) base URL string (strips whitespace and trailing slashes).
    static func normalizeURLString(_ raw: String) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              var components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = components.host,
              !host.isEmpty else {
            return nil
        }
        components.scheme = scheme
        while components.path.hasSuffix("/") {
            components.path.removeLast()
        }
        components.query = nil
        components.fragment = nil
        return components.url?.absoluteString
    }

    private let userDefaults: UserDefaults
    private let urlBox: LockedValue<URL>

    @Published var apiBaseURLString: String
    #if DEBUG
    @Published var showConfigSheet: Bool = false
    #endif
    @Published var reloadToken: UUID = UUID()

    /// Thread-safe snapshot of the current backend base URL for `MindWeaveSchemeHandler`.
    nonisolated var apiBaseURL: URL {
        urlBox.get()
    }

    init(userDefaults: UserDefaults = .standard) {
        self.userDefaults = userDefaults
        let resolvedString: String
        #if DEBUG
        let saved = userDefaults.string(forKey: Self.storageKey).flatMap(Self.normalizeURLString)
        if let saved, saved != Self.legacyPlaceholderURLString {
            resolvedString = saved
        } else {
            resolvedString = Self.defaultBaseURLString
            if saved == Self.legacyPlaceholderURLString {
                userDefaults.removeObject(forKey: Self.storageKey)
            }
        }
        #else
        // Release builds strictly lock to Info.plist MWDefaultAPIBaseURL and purge stale overrides.
        userDefaults.removeObject(forKey: Self.storageKey)
        resolvedString = Self.defaultBaseURLString
        #endif
        let resolvedURL = URL(string: resolvedString) ?? URL(string: Self.fallbackBaseURLString)!
        self.apiBaseURLString = resolvedString
        self.urlBox = LockedValue(resolvedURL)
    }

    /// Requests a clean reload of `mindweave://app/` without changing the URL.
    func triggerReload() {
        reloadToken = UUID()
    }

    #if DEBUG
    /// Updates and persists the backend base URL, then triggers a clean WebView reload.
    @discardableResult
    func updateBaseURL(_ raw: String) -> Bool {
        guard let normalized = Self.normalizeURLString(raw),
              let url = URL(string: normalized) else {
            return false
        }
        userDefaults.set(normalized, forKey: Self.storageKey)
        urlBox.set(url)
        apiBaseURLString = normalized
        reloadToken = UUID()
        return true
    }

    /// Restores the build-time default server URL and reloads the WebView.
    func resetToDefault() {
        let fallback = Self.defaultBaseURLString
        userDefaults.removeObject(forKey: Self.storageKey)
        if let url = URL(string: fallback) {
            urlBox.set(url)
        }
        apiBaseURLString = fallback
        reloadToken = UUID()
    }

    /// Handles `mindweave://server?url=...` and `mindweave://config` deep links in Debug builds only.
    func handleIncomingURL(_ url: URL) {
        guard url.scheme?.lowercased() == MindWeaveSchemeHandler.scheme else {
            return
        }
        let host = url.host?.lowercased() ?? ""
        let path = url.path.trimmingCharacters(in: CharacterSet(charactersIn: "/")).lowercased()

        if host == "config" || path == "config" {
            showConfigSheet = true
            return
        }

        guard host == "server" || path == "server" else {
            return
        }

        let components = URLComponents(url: url, resolvingAgainstBaseURL: false)
        let rawURL = components?.queryItems?.first(where: { $0.name == "url" })?.value
        let shouldOpenSheet = components?.queryItems?.first(where: { $0.name == "open" })?.value == "1"

        if let rawURL, updateBaseURL(rawURL) {
            NativeHaptics.shared.trigger("success")
            if shouldOpenSheet {
                showConfigSheet = true
            }
        } else {
            showConfigSheet = true
        }
    }
    #endif
}

/// Dynamic status bar, appearance & cold-launch splash store bridged from `mwNativeUI`.
/// Defaults strictly to `.light` so iOS renders dark ink status-bar icons (`9:41`, Cellular, Wi-Fi,
/// Battery >12:1 contrast on `#F5EFE6`) and summons the light system keyboard matching warm stationery,
/// while supporting dynamic dark-theme switching if WebApp explicitly requests it (`Part II #1` & `#6`).
@MainActor
final class AppAppearanceStore: ObservableObject {
    @Published private(set) var preferredColorScheme: ColorScheme = .light
    @Published private(set) var isDarkBackdrop: Bool = false
    @Published private(set) var isDarkThemeActive: Bool = false
    @Published private(set) var currentStyleName: String = "dark"
    @Published private(set) var isLaunchSplashVisible: Bool = true

    /// Smoothly fades out (`0.22s` easeOut) the `t=0ms` branded native launch splash once initial
    /// `WKWebView` navigation finishes or the 4-second max safety fallback fires (`Part II #1`).
    func dismissLaunchSplash() {
        guard isLaunchSplashVisible else { return }
        withAnimation(.easeOut(duration: 0.22)) {
            isLaunchSplashVisible = false
        }
    }

    /// Applies a requested status bar style (`"dark"` | `"light"` | `"auto"`) or theme (`"evening"` | `"porcelain"`),
    /// defaulting to `.light` UI appearance unless an explicit dark theme or verified dark backdrop is active.
    @discardableResult
    func applyStatusBarStyle(
        _ raw: String,
        allowStatusBarOnlyDarkOverride: Bool = false
    ) -> String {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "evening", "darktheme", "dark_theme", "darkbackdrop", "obsidian":
            preferredColorScheme = .dark
            isDarkBackdrop = true
            isDarkThemeActive = true
            currentStyleName = "light"
        case "light", "lightcontent", "white":
            if allowStatusBarOnlyDarkOverride {
                preferredColorScheme = .dark
                isDarkBackdrop = false
                isDarkThemeActive = false
                currentStyleName = "light"
            } else {
                preferredColorScheme = .light
                isDarkBackdrop = false
                isDarkThemeActive = false
                currentStyleName = "dark"
            }
        case "dark", "darkcontent", "black", "porcelain", "lightbackdrop", "morning", "lighttheme", "auto", "default":
            preferredColorScheme = .light
            isDarkBackdrop = false
            isDarkThemeActive = false
            currentStyleName = "dark"
        default:
            preferredColorScheme = .light
            isDarkBackdrop = false
            isDarkThemeActive = false
            currentStyleName = "dark"
        }
        return currentStyleName
    }
}

/// Immediate `t=0ms` native branded launch splash (`#F5EFE6` warm paper + serif `络` seal + `心络` + subtitle)
/// eliminating blank `#FFFFFF` / empty parchment cold-boot frames while `WKWebView` initializes (`Part II #1`).
private struct MindWeaveLaunchSplashView: View {
    private static let parchmentPaper = Color(red: 0.961, green: 0.937, blue: 0.902)
    private static let sealCardFill = Color(red: 0.984, green: 0.969, blue: 0.945)
    private static let sealCinnabar = Color(red: 0.565, green: 0.235, blue: 0.180)
    private static let sealBorder = Color(red: 0.725, green: 0.584, blue: 0.443)
    private static let warmInk = Color(red: 0.200, green: 0.173, blue: 0.153)
    private static let warmSubtitle = Color(red: 0.459, green: 0.408, blue: 0.361)

    var body: some View {
        ZStack {
            Self.parchmentPaper
                .ignoresSafeArea()

            VStack(spacing: 14) {
                ZStack {
                    RoundedRectangle(cornerRadius: 16, style: .continuous)
                        .fill(Self.sealCardFill)
                        .frame(width: 64, height: 64)
                        .overlay(
                            RoundedRectangle(cornerRadius: 16, style: .continuous)
                                .stroke(Self.sealBorder.opacity(0.45), lineWidth: 1)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 12, style: .continuous)
                                .stroke(Self.sealCinnabar.opacity(0.28), lineWidth: 0.75)
                                .padding(4)
                        )
                        .shadow(color: Color.black.opacity(0.04), radius: 10, x: 0, y: 4)

                    Text("络")
                        .font(.system(size: 30, weight: .semibold, design: .serif))
                        .foregroundColor(Self.sealCinnabar)
                }

                Text("心络")
                    .font(.system(size: 24, weight: .semibold, design: .serif))
                    .foregroundColor(Self.warmInk)

                Text("私密生活与朋友手帐")
                    .font(.system(size: 13, weight: .regular))
                    .foregroundColor(Self.warmSubtitle)
            }
        }
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

extension Notification.Name {
    static let mindWeaveShortcutAction = Notification.Name("app.mindweave.shortcutAction")
    #if DEBUG
    static let mindWeaveDebugOpenURL = Notification.Name("app.mindweave.debugOpenURL")
    #endif
}

/// Captures Home Screen Quick Action (`UIApplicationShortcutItem`) launches and taps,
/// forwarding them cleanly to `WebContainerView` as `shortcut.action` bridge events.
@MainActor
final class MindWeaveAppDelegate: NSObject, UIApplicationDelegate {
    private static let pendingShortcutBox = LockedValue<String?>(nil)

    func application(
        _ application: UIApplication,
        configurationForConnecting connectingSceneSession: UISceneSession,
        options: UIScene.ConnectionOptions
    ) -> UISceneConfiguration {
        if let shortcut = options.shortcutItem {
            Self.dispatchShortcut(shortcut.type)
        }
        #if DEBUG
        if let firstURL = options.urlContexts.first?.url {
            NotificationCenter.default.post(
                name: .mindWeaveDebugOpenURL,
                object: nil,
                userInfo: ["url": firstURL]
            )
        }
        #endif
        let config = UISceneConfiguration(name: nil, sessionRole: connectingSceneSession.role)
        config.delegateClass = MindWeaveSceneDelegate.self
        return config
    }

    static func dispatchShortcut(_ shortcutType: String) {
        pendingShortcutBox.set(shortcutType)
        NotificationCenter.default.post(
            name: .mindWeaveShortcutAction,
            object: nil,
            userInfo: ["shortcutType": shortcutType]
        )
    }

    static func consumePendingShortcut() -> String? {
        let value = pendingShortcutBox.get()
        pendingShortcutBox.set(nil)
        return value
    }
}

@MainActor
final class MindWeaveSceneDelegate: NSObject, UIWindowSceneDelegate {
    func windowScene(
        _ windowScene: UIWindowScene,
        performActionFor shortcutItem: UIApplicationShortcutItem,
        completionHandler: @escaping (Bool) -> Void
    ) {
        MindWeaveAppDelegate.dispatchShortcut(shortcutItem.type)
        completionHandler(true)
    }

    #if DEBUG
    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        guard let url = URLContexts.first?.url else { return }
        NotificationCenter.default.post(
            name: .mindWeaveDebugOpenURL,
            object: nil,
            userInfo: ["url": url]
        )
    }
    #endif
}

@main
struct MindWeaveApp: App {
    @UIApplicationDelegateAdaptor(MindWeaveAppDelegate.self) private var appDelegate
    @StateObject private var config = ServerConfigStore()
    @StateObject private var biometricLock = BiometricLockManager()
    @StateObject private var appearance = AppAppearanceStore()
    @Environment(\.scenePhase) private var scenePhase

    /// Warm stationery parchment backdrop (`#F5EFE6`) matching `UILaunchScreen`, `WebContainerView`, & `index.html`.
    private static let porcelainBackdrop = Color(red: 0.961, green: 0.937, blue: 0.902)
    /// Dark obsidian backdrop (`#0F1114`) matching explicit Evening Mode and Darkroom Lightbox.
    private static let obsidianBackdrop = Color(red: 0.059, green: 0.067, blue: 0.078)

    var body: some Scene {
        WindowGroup {
            ZStack {
                (appearance.isDarkBackdrop ? Self.obsidianBackdrop : Self.porcelainBackdrop)
                    .ignoresSafeArea()

                WebContainerView(config: config, biometricLock: biometricLock, appearance: appearance)
                    .ignoresSafeArea()
                    .accessibilityHidden(biometricLock.shouldCoverContent)

                if appearance.isLaunchSplashVisible {
                    MindWeaveLaunchSplashView()
                        .ignoresSafeArea()
                        .transition(.opacity)
                        .zIndex(50)
                }

                if biometricLock.shouldCoverContent {
                    PorcelainLockCurtainView(lockManager: biometricLock)
                        .ignoresSafeArea()
                        .transition(.opacity)
                        .zIndex(100)
                }
            }
            .preferredColorScheme(biometricLock.shouldCoverContent ? .light : appearance.preferredColorScheme)
            // Instant (0ms) veil insertion prevents App Switcher snapshot leakage; animate unlock dismissal only.
            .animation(
                biometricLock.shouldCoverContent ? nil : .easeOut(duration: 0.16),
                value: biometricLock.shouldCoverContent
            )
            // Single-parameter `.onChange` keeps 100% iOS 16.0 deployment-target compatibility!
            .onChange(of: scenePhase) { newPhase in
                biometricLock.handleScenePhaseChange(newPhase)
            }
            .task {
                NativeAudioStore.cleanupStaleTempDirectories()
                if biometricLock.isLocked {
                    biometricLock.triggerUnlock(userInitiated: false)
                }
                // 9.0s max safety fallback so the launch splash stays mounted until WebApp ready without ever getting stuck (`Part II #1`).
                try? await Task.sleep(nanoseconds: 9_000_000_000)
                appearance.dismissLaunchSplash()
            }
            #if DEBUG
            .sheet(isPresented: $config.showConfigSheet) {
                ServerConfigSheet(config: config)
            }
            .onOpenURL { url in
                config.handleIncomingURL(url)
            }
            .onReceive(NotificationCenter.default.publisher(for: .mindWeaveDebugOpenURL)) { note in
                if let url = note.userInfo?["url"] as? URL {
                    config.handleIncomingURL(url)
                }
            }
            #endif
        }
    }
}
