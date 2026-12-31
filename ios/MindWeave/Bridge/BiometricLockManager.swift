import Combine
import Foundation
import LocalAuthentication
import SwiftUI
import UIKit

/// Strictly `Sendable` result crossing from `LocalAuthentication` back to `@MainActor`.
enum BiometricEvalResult: Sendable {
    case authenticated
    case cancelled
    case passcodeUnavailable(String)
    case failed(String)
}

/// Strictly `Sendable` capability snapshot bridged to Settings JS via `mwBiometrics`.
struct BiometricCapabilities: Sendable {
    let available: Bool
    let enabled: Bool
    let locked: Bool
    let biometryKind: String // "faceID" | "touchID" | "opticID" | "passcode" | "none"
    let labelCn: String
    let graceSeconds: Int    // 0 | 60 | 300
}

/// Non-isolated owner of `NotificationCenter` observer tokens so `deinit` cleanly unregisters
/// observers without violating Swift 6 `@MainActor` isolation or `OSAllocatedUnfairLock` `Sendable` bounds.
private final class NotificationObserverBag: @unchecked Sendable {
    private let lock = NSLock()
    private var tokens: [NSObjectProtocol] = []

    func append(_ token: NSObjectProtocol) {
        lock.lock()
        tokens.append(token)
        lock.unlock()
    }

    deinit {
        lock.lock()
        let copy = tokens
        tokens.removeAll()
        lock.unlock()
        for token in copy {
            NotificationCenter.default.removeObserver(token)
        }
    }
}

/// Swift 6 strict-concurrency-safe, iOS 16+ compatible Face ID / Touch ID / Passcode App Lock
/// & App-Switcher Porcelain Privacy Veil manager (`MW-044`).
///
/// Design invariants:
/// - Uses `ObservableObject` + `@Published` (NEVER iOS 17-only `@Observable` since deployment target is 16.0).
/// - Fresh `LAContext()` is instantiated ONLY inside `nonisolated static func evaluatePolicyAsync`
///   so non-`Sendable` `LAContext` never crosses actor boundaries.
/// - Instant 0ms veil on `willResignActiveNotification` / `.inactive` prevents App Switcher leakage.
/// - Strict background lock enforcement: transient modal grace NEVER bypasses `.background` shielding
///   or re-locking when returning from background after `graceSeconds` expires.
/// - Zero permanent lockout: if device passcode/biometry is disabled while App Lock is enabled
///   (`.passcodeNotSet` / `.biometryNotAvailable`), gracefully offers MindWeave session re-auth
///   fallback & auto-disable with a clear notice instead of bricking the app.
@MainActor
final class BiometricLockManager: ObservableObject {
    static let storageKey = "app.mindweave.biometricLockEnabled"
    static let graceStorageKey = "app.mindweave.biometricLockGraceSeconds"
    private static let allowedGraceValues: Set<Int> = [0, 60, 300]
    private static let maxTransientInactiveSuppression: TimeInterval = 2.5

    @Published private(set) var isEnabled: Bool
    @Published private(set) var isLocked: Bool
    @Published private(set) var isPrivacyShieldVisible: Bool = false
    @Published private(set) var isAuthenticating: Bool = false
    @Published private(set) var isPasscodeUnavailable: Bool = false
    @Published private(set) var isAwaitingReauthFallback: Bool = false
    @Published private(set) var graceSeconds: Int
    @Published private(set) var lastErrorMessage: String?
    @Published private(set) var fallbackNoticeMessage: String?

    private let userDefaults: UserDefaults
    private let biometryInfoProvider: () -> (available: Bool, kind: String, label: String)
    private let observerBag = NotificationObserverBag()
    private var userCancelledCurrentSession: Bool = false
    private var backgroundUptime: TimeInterval?
    private var suppressInactiveUntilUptime: TimeInterval = 0
    private var lastAuthTask: Task<Void, Never>?

    /// Cached biometry descriptor so SwiftUI `body` redraws never invoke fresh `LAContext` IPC.
    @Published private(set) var cachedBiometryKind: String = "passcode"
    @Published private(set) var cachedBiometryLabelCn: String = "设备密码"

    /// Callback consulted before locking so an active voice recording is never interrupted.
    var isVoiceRecordingActive: (() -> Bool)?

    /// Callback invoked when App Lock degrades due to removed device passcode (`P0-12` / `MW-044`).
    /// The curtain stays raised (`shouldCoverContent == true`) until `onPasscodeDisabledFallback`
    /// wipes native sensitive caches + JS session tokens, verifies Auth Gate is shown, and invokes
    /// its completion closure so private journal content can NEVER be silently exposed.
    var onPasscodeDisabledFallback: (@MainActor (String, @escaping @MainActor () -> Void) -> Void)?

    /// Briefly suppresses ONLY transient foreground `.inactive` flickering while presenting
    /// an out-of-process system modal (e.g. `PHPicker` or permission prompt).
    /// NEVER bypasses `.background` shielding or background grace re-locking (`MW-044`).
    func suppressNextInactiveLock(forSeconds duration: TimeInterval = 2.0) {
        let clamped = max(0.3, min(duration, Self.maxTransientInactiveSuppression))
        let target = ProcessInfo.processInfo.systemUptime + clamped
        if target > suppressInactiveUntilUptime {
            suppressInactiveUntilUptime = target
        }
    }

    /// Show opaque porcelain privacy veil whenever locked, awaiting re-auth fallback, or when iOS snapshots App Switcher.
    var shouldCoverContent: Bool {
        isLocked || isPrivacyShieldVisible || isAwaitingReauthFallback
    }

    init(
        userDefaults: UserDefaults = .standard,
        biometryInfoProvider: @escaping () -> (available: Bool, kind: String, label: String) = BiometricLockManager.queryBiometryInfo
    ) {
        self.userDefaults = userDefaults
        self.biometryInfoProvider = biometryInfoProvider
        let savedEnabled = userDefaults.bool(forKey: Self.storageKey)
        let rawGrace = (userDefaults.object(forKey: Self.graceStorageKey) as? Int) ?? 0
        self.isEnabled = savedEnabled
        self.isLocked = savedEnabled
        self.graceSeconds = Self.allowedGraceValues.contains(rawGrace) ? rawGrace : 0
        let initial = biometryInfoProvider()
        self.cachedBiometryKind = initial.kind
        self.cachedBiometryLabelCn = initial.label
        if savedEnabled && !initial.available {
            self.isPasscodeUnavailable = true
            self.lastErrorMessage = "设备未开启系统密码或生物识别，可前往系统设置开启，或重新验证心络账号并关闭应用锁"
        }
        installLifecycleObservers()
    }

    private func installLifecycleObservers() {
        let resignToken = NotificationCenter.default.addObserver(
            forName: UIApplication.willResignActiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.handleWillResignActive()
            }
        }
        observerBag.append(resignToken)

        let bgToken = NotificationCenter.default.addObserver(
            forName: UIApplication.didEnterBackgroundNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.handleDidEnterBackground()
            }
        }
        observerBag.append(bgToken)
    }

    private func setPrivacyShieldInstant(_ visible: Bool) {
        var tx = Transaction()
        tx.disablesAnimations = true
        withTransaction(tx) {
            isPrivacyShieldVisible = visible
        }
    }

    private func handleWillResignActive() {
        guard isEnabled else { return }
        let nowUptime = ProcessInfo.processInfo.systemUptime
        if !isAuthenticating && nowUptime > suppressInactiveUntilUptime {
            // Synchronous 0ms veil insertion BEFORE iOS captures the App Switcher snapshot (`MW-044`).
            setPrivacyShieldInstant(true)
        }
    }

    private func handleDidEnterBackground() {
        guard isEnabled else { return }
        let nowUptime = ProcessInfo.processInfo.systemUptime
        // Entering background ALWAYS cancels any transient modal grace window (`MW-044` anti-bypass!).
        suppressInactiveUntilUptime = 0
        lastAuthTask?.cancel()
        isAuthenticating = false
        userCancelledCurrentSession = false
        if backgroundUptime == nil {
            backgroundUptime = nowUptime
        }
        setPrivacyShieldInstant(true)
        if graceSeconds == 0 && !(isVoiceRecordingActive?() ?? false) {
            isLocked = true
        }
    }

    nonisolated private static func queryBiometryInfo() -> (available: Bool, kind: String, label: String) {
        let context = LAContext()
        var authError: NSError?
        let canAuth = context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &authError)
        if context.biometryType == .faceID {
            return (canAuth, "faceID", "面容 ID")
        } else if context.biometryType == .touchID {
            return (canAuth, "touchID", "触控 ID")
        } else if #available(iOS 17.0, *), context.biometryType == .opticID {
            return (canAuth, "opticID", "视控 ID")
        } else {
            return (canAuth, canAuth ? "passcode" : "none", canAuth ? "设备密码" : "未开启设备锁")
        }
    }

    func capabilities() -> BiometricCapabilities {
        let info = biometryInfoProvider()
        cachedBiometryKind = info.kind
        cachedBiometryLabelCn = info.label
        if isEnabled && !info.available {
            isPasscodeUnavailable = true
        } else if info.available {
            isPasscodeUnavailable = false
        }
        return BiometricCapabilities(
            available: info.available,
            enabled: isEnabled,
            locked: isLocked,
            biometryKind: info.kind,
            labelCn: info.label,
            graceSeconds: graceSeconds
        )
    }

    /// Updates background re-lock grace window (`0` immediate, `60` 1 min, `300` 5 min).
    @discardableResult
    func setGraceSeconds(_ seconds: Int) -> Int {
        let clamped = Self.allowedGraceValues.contains(seconds) ? seconds : 0
        graceSeconds = clamped
        userDefaults.set(clamped, forKey: Self.graceStorageKey)
        return clamped
    }

    /// Observe SwiftUI `@Environment(\.scenePhase)` here — immune to Face ID `.inactive` loops
    /// and hardened against modal-grace background bypass (`MW-044`).
    func handleScenePhaseChange(_ phase: ScenePhase) {
        guard isEnabled else {
            if !isAwaitingReauthFallback {
                isPrivacyShieldVisible = false
                isLocked = false
                isPasscodeUnavailable = false
            }
            backgroundUptime = nil
            suppressInactiveUntilUptime = 0
            return
        }

        let nowUptime = ProcessInfo.processInfo.systemUptime
        switch phase {
        case .background:
            // Entering background ALWAYS revokes any transient modal suppression and covers content immediately.
            suppressInactiveUntilUptime = 0
            lastAuthTask?.cancel()
            isAuthenticating = false
            userCancelledCurrentSession = false
            if backgroundUptime == nil {
                backgroundUptime = nowUptime
            }
            setPrivacyShieldInstant(true)
            if graceSeconds == 0
                && !(isVoiceRecordingActive?() ?? false) {
                isLocked = true
            }
        case .inactive:
            // Cover App Switcher snapshot immediately WITHOUT mutating `isLocked` (prevents Face ID loop!).
            if !isAuthenticating && nowUptime > suppressInactiveUntilUptime {
                setPrivacyShieldInstant(true)
            }
        case .active:
            if !isAwaitingReauthFallback {
                isPrivacyShieldVisible = false
            }
            // Refresh device passcode availability on return from iOS Settings.
            let info = biometryInfoProvider()
            cachedBiometryKind = info.kind
            cachedBiometryLabelCn = info.label
            isPasscodeUnavailable = !info.available

            if let bgTime = backgroundUptime {
                let elapsed = nowUptime - bgTime
                backgroundUptime = nil
                // Returning from background ALWAYS enforces grace window — modalGrace NEVER bypasses lock!
                suppressInactiveUntilUptime = 0
                if elapsed >= Double(graceSeconds)
                    && !(isVoiceRecordingActive?() ?? false) {
                    isLocked = true
                }
            }
            if isLocked && !isAuthenticating && !userCancelledCurrentSession && !isAwaitingReauthFallback {
                triggerUnlock(userInitiated: false)
            }
        @unknown default:
            setPrivacyShieldInstant(true)
        }
    }

    /// Trigger Face ID / Touch ID / Passcode unlock. `userInitiated: true` resets cancel suppression.
    func triggerUnlock(userInitiated: Bool) {
        guard isLocked, !isAuthenticating else { return }
        if userInitiated {
            userCancelledCurrentSession = false
            lastErrorMessage = nil
        }
        isAuthenticating = true
        lastAuthTask?.cancel()
        lastAuthTask = Task { @MainActor [weak self] in
            let result = await Self.evaluatePolicyAsync(reason: "验证身份以翻开你的心络手帐")
            guard let self, !Task.isCancelled else { return }
            self.isAuthenticating = false
            switch result {
            case .authenticated:
                NativeHaptics.shared.trigger("memorySeal")
                self.isPasscodeUnavailable = false
                self.isAwaitingReauthFallback = false
                self.lastErrorMessage = nil
                self.fallbackNoticeMessage = nil
                self.userCancelledCurrentSession = false
                self.isLocked = false
            case .cancelled:
                self.userCancelledCurrentSession = true
                self.lastErrorMessage = nil
            case .passcodeUnavailable(let msg):
                NativeHaptics.shared.trigger("warning")
                self.isPasscodeUnavailable = true
                self.userCancelledCurrentSession = true
                self.lastErrorMessage = msg
            case .failed(let msg):
                NativeHaptics.shared.trigger("warning")
                self.userCancelledCurrentSession = true
                self.lastErrorMessage = msg
            }
        }
    }

    /// Fail-closed lockout recovery when device passcode/biometry was disabled in iOS Settings (`P0-12` / `MW-044`):
    /// immediately purges local audio caches and keeps BOTH the porcelain curtain raised (`shouldCoverContent == true`)
    /// AND the persisted App Lock flag enabled until `onPasscodeDisabledFallback` finishes clearing native/WebKit
    /// session caches and confirms JS Auth Gate is displayed, then invokes `completePasscodeFallbackAfterReauthReady()`.
    func recoverFromUnavailablePasscode() {
        let info = biometryInfoProvider()
        guard !info.available else {
            // User re-enabled passcode in iOS Settings — proceed directly with normal owner verification!
            isPasscodeUnavailable = false
            triggerUnlock(userInitiated: true)
            return
        }
        let notice = "检测到系统已关闭设备密码，已自动关闭应用锁，请重新验证心络账号以继续使用。"
        _ = NativeAudioStore.shared.purgeAllLocalAudio()
        isAuthenticating = false
        userCancelledCurrentSession = false
        backgroundUptime = nil
        suppressInactiveUntilUptime = 0
        lastErrorMessage = nil
        fallbackNoticeMessage = notice
        // Fail-closed: keep curtain raised & storageKey=true until async WKWebsiteDataStore/JS wipe confirms Auth Gate!
        isAwaitingReauthFallback = true
        setPrivacyShieldInstant(true)
        isLocked = true
        NativeHaptics.shared.trigger("gentleWarn")
        onPasscodeDisabledFallback?(notice) { [weak self] in
            self?.completePasscodeFallbackAfterReauthReady()
        }
    }

    /// Persists App Lock disabled and lifts the privacy curtain strictly AFTER native session caches
    /// and JS Auth Gate re-auth wipe are confirmed complete (closes sub-50ms mid-wipe crash window).
    func completePasscodeFallbackAfterReauthReady() {
        isEnabled = false
        userDefaults.set(false, forKey: Self.storageKey)
        isAwaitingReauthFallback = false
        isLocked = false
        isPrivacyShieldVisible = false
        isPasscodeUnavailable = false
    }

    /// Opens iOS Settings so the user can re-enable a device passcode or Face ID / Touch ID.
    func openSystemSettings() {
        guard let url = URL(string: UIApplication.openSettingsURLString) else { return }
        UIApplication.shared.open(url, options: [:], completionHandler: nil)
    }

    /// Settings JS toggle (`mwBiometrics`): verifies owner identity BEFORE enabling or disabling lock.
    /// If disabling while device passcode was turned off, degrades gracefully instead of bricking the toggle.
    func setLockEnabled(_ enable: Bool) async -> (ok: Bool, enabled: Bool, error: String?) {
        if enable == isEnabled {
            return (true, isEnabled, nil)
        }
        let reason = enable ? "开启应用锁，保护你的私密手帐" : "验证身份以关闭应用锁"
        isAuthenticating = true
        let result = await Self.evaluatePolicyAsync(reason: reason)
        isAuthenticating = false
        switch result {
        case .authenticated:
            isEnabled = enable
            userDefaults.set(enable, forKey: Self.storageKey)
            isPasscodeUnavailable = false
            if !enable {
                isLocked = false
                isPrivacyShieldVisible = false
                backgroundUptime = nil
            }
            NativeHaptics.shared.trigger("memorySeal")
            return (true, isEnabled, nil)
        case .cancelled:
            return (false, isEnabled, "已取消验证")
        case .passcodeUnavailable(let msg):
            if !enable {
                // Never trap the user with an un-toggleable lock after they removed device passcode!
                isEnabled = false
                userDefaults.set(false, forKey: Self.storageKey)
                isLocked = false
                isPrivacyShieldVisible = false
                isPasscodeUnavailable = false
                backgroundUptime = nil
                return (true, false, nil)
            }
            return (false, isEnabled, msg)
        case .failed(let msg):
            return (false, isEnabled, msg)
        }
    }

    /// Fresh non-isolated `LAContext` per evaluation: zero `Sendable` / actor-isolation violations in Swift 6!
    nonisolated private static func evaluatePolicyAsync(reason: String) async -> BiometricEvalResult {
        let context = LAContext()
        context.localizedCancelTitle = "稍后再看"
        var canErr: NSError?
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &canErr) else {
            if let laErr = canErr as? LAError {
                switch laErr.code {
                case .passcodeNotSet, .biometryNotAvailable, .biometryNotEnrolled:
                    return .passcodeUnavailable("检测到设备未开启密码或面容 ID，可前往系统设置开启，或使用心络账号重新验证以解除锁屏")
                default:
                    break
                }
            }
            return .passcodeUnavailable("当前设备未开启系统密码或面容 ID，可前往系统设置开启，或使用心络账号重新验证以解除锁屏")
        }
        do {
            let ok = try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
            return ok ? .authenticated : .failed("验证未通过，请轻点重试")
        } catch let error as LAError {
            switch error.code {
            case .userCancel, .systemCancel, .appCancel:
                return .cancelled
            case .passcodeNotSet, .biometryNotAvailable:
                return .passcodeUnavailable("检测到设备未开启密码或面容 ID，可前往系统设置开启，或使用心络账号重新验证以解除锁屏")
            case .biometryNotEnrolled:
                return .passcodeUnavailable("设备尚未录入生物识别且无法验证密码，请前往系统设置开启或重新验证心络账号")
            default:
                return .failed("暂时无法验证身份，请轻点重试")
            }
        } catch {
            return .failed("暂时无法验证身份，请轻点重试")
        }
    }
}
